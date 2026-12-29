"""Jobs named as safe run beside each other; all others still wait for one lock."""
from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from contextlib import contextmanager, redirect_stderr
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import yaml

import sandbox.commands.ci as ci
from sandbox.ci import lanes

PLAIN = {"name": "CI", "on": "push", "jobs": {"test": {
    "runs-on": "ubuntu-latest",
    "steps": [{"uses": "actions/checkout@v4"}, {"run": "npm ci && npm test"}]}}}


def job(**extra) -> dict:
    return {**PLAIN, "jobs": {"test": {**PLAIN["jobs"]["test"], **extra}}}


class LaneCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base, self.swept = Path(directory.name).resolve(), []
        self.locks, self.host = [], {"ci": {"side_by_side": ["one/ci.yml/test", "two/ci.yml/test"]}}
        for patcher in (patch.object(ci, "RUNTIME_DIR", self.base / "runtime"),
                        patch.dict(os.environ, {"HOME": str(self.base), "XDG_CONFIG_HOME": str(self.base / "config")}),
                        patch("sandbox.config.local_file.read_local_config", lambda: self.host),
                        patch.object(ci, "_act_binary", return_value="act"),
                        patch("sandbox.ci.lanes.sweep", self.swept.append),
                        patch.object(ci, "_core", return_value=SimpleNamespace(project_lock=self.lock))):
            patcher.start()
            self.addCleanup(patcher.stop)

    @contextmanager
    def lock(self, root):
        from sandbox.project_registry.lifecycle import project_writer
        self.locks.append(Path(root))
        with project_writer(root, self.base / "runtime" / "locks"):
            yield

    def checkout(self, name: str, workflow: dict = PLAIN) -> Path:
        root = self.base / name
        root.mkdir(exist_ok=True)
        (root / "ci.yml").write_text(yaml.safe_dump(workflow))
        return root

    @staticmethod
    def write(root: Path, name: str, content: object) -> None:
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(content if isinstance(content, str) else json.dumps(content))

    def cell(self, root: Path, **options) -> dict:
        options = {"runtime": "none", "workflow_name": "ci.yml", **options}
        return ci._run_cell_with_act({}, {"cell": {}, "job_id": "test"}, root, root / "ci.yml",
                                     root / "secrets.env", False, 30, **options)

    def alone(self, root: Path, **options) -> tuple[list[str], str]:
        """act's command for one cell, and what was said on stderr."""
        said, commands = StringIO(), []
        with redirect_stderr(said), patch("sandbox.ci.act.run") as run:
            run.side_effect = lambda cmd, **_kwargs: commands.append(cmd) or SimpleNamespace(
                returncode=0, stdout="", stderr="")
            self.assertEqual(self.cell(root, **options)["status"], "passed")
        return commands[0], said.getvalue()

    def assert_keeps_the_lock(self, root: Path, reason: str = "", **options) -> None:
        self.locks.clear()
        cmd, said = self.alone(root, **options)
        expected = [lanes.checkout_lock(ci.RUNTIME_DIR, root), ci.RUNTIME_DIR / ".ci-act"]
        if reason == "more than 3 GB":
            expected.append(ci.RUNTIME_DIR / ".ci-act-2")
        self.assertEqual(self.locks, expected)
        self.assertEqual(cmd[cmd.index("-W") + 1], str(root / "ci.yml"))
        self.assertFalse({"--network=bridge", "--no-cache-server", "--action-cache-path"} & set(cmd))
        self.assertEqual(self.swept, [])
        self.assertEqual(len(said.splitlines()), 1 if reason else 0, said)
        self.assertIn(reason, said)

    def assert_gets_a_lane(self, root: Path, **options) -> None:
        cmd, said = self.alone(root, **options)
        self.assertIn("--network=bridge", cmd)
        self.assertEqual(said, "")

    def together(self, first, second, *, first_options=None) -> bool:
        """Whether act ran for both checkouts at the same time."""
        meeting, met, self.commands = threading.Barrier(2), [], []
        first_running = threading.Event()

        def run(cmd, **_kwargs):
            self.commands.append((cmd, yaml.safe_load(Path(cmd[cmd.index("-W") + 1]).read_text())))
            first_running.set()
            try:
                meeting.wait(timeout=2)
                met.append(True)
            except threading.BrokenBarrierError:
                pass
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        with patch("sandbox.ci.act.run", side_effect=run):
            first_run = threading.Thread(target=self.cell, args=(first,), kwargs=first_options or {})
            second_run = threading.Thread(target=self.cell, args=(second,))
            first_run.start()
            self.assertTrue(first_running.wait(5))
            second_run.start()
            first_run.join(30)
            second_run.join(30)
        self.assertEqual(len(self.commands), 2)
        return len(met) == 2


class SideBySideTests(LaneCase):
    def test_two_named_cells_run_together_with_names_and_networks_of_their_own(self):
        self.assertTrue(self.together(self.checkout("one"), self.checkout("two")))
        names = {workflow["jobs"]["test"]["name"] for _cmd, workflow in self.commands}
        self.assertEqual(len(names), 2)
        for cmd, _workflow in self.commands:
            self.assertIn("--network=bridge", cmd)
            self.assertIn("--no-cache-server", cmd)
            self.assertFalse(Path(cmd[cmd.index("-W") + 1]).exists())
        self.assertEqual(sum("--action-cache-path" in cmd for cmd, _workflow in self.commands), 1)

    def test_a_run_finds_what_a_killed_run_of_its_lane_left(self):
        names = []
        for _ in range(2):  # One after the other: both get the first lane.
            with patch("sandbox.ci.act.run") as run:
                run.side_effect = lambda cmd, **_kwargs: names.append(
                    yaml.safe_load(Path(cmd[cmd.index("-W") + 1]).read_text())["jobs"]["test"]["name"]) or (
                    SimpleNamespace(returncode=0, stdout="", stderr=""))
                self.cell(self.checkout("one"))
        self.assertEqual(names[0], names[1])
        mark = lanes.lane_mark(ci.RUNTIME_DIR, 0)
        self.assertIn(mark, names[0])
        self.assertEqual(self.swept, [mark, mark])
        others = {lanes.lane_mark(ci.RUNTIME_DIR, 1), lanes.lane_mark(self.base / "another", 0)}
        self.assertEqual(len(others | {mark}), 3)

    def test_a_named_cell_does_not_wait_for_one_that_holds_the_lock(self):
        self.host = {"ci": {"side_by_side": ["two/ci.yml/test"]}}
        self.assertTrue(self.together(self.checkout("one"), self.checkout("two")))
        self.assertEqual(sorted("--network=bridge" in cmd for cmd, _workflow in self.commands), [False, True])

    def test_unnamed_cells_run_one_at_a_time(self):
        self.host = None
        self.assertFalse(self.together(self.checkout("one"), self.checkout("two")))

    def test_the_second_lane_shares_no_cache_with_the_first(self):
        self.assertEqual(lanes.act_options(0), ["--network=bridge", "--no-cache-server"])
        second = lanes.act_options(1)
        self.assertTrue(second[second.index("--action-cache-path") + 1].endswith("act-lane-2"))
        self.assertIn("RUNNER_TOOL_CACHE=/opt/hostedtoolcache/lane-2", second)
        self.assertFalse([item for item in lanes.act_options(1, as_runner=True) if "TOOL" in item])

    def test_cells_of_one_checkout_never_run_together(self):
        root = self.checkout("one")
        self.assertFalse(self.together(root, root))

    def test_named_stateless_cell_waits_for_a_wordpress_cell_in_its_checkout(self):
        root = self.checkout("one")
        self.assertFalse(self.together(root, root, first_options={"runtime": "sandbox"}))
        self.assertNotIn("--network=bridge", self.commands[0][0])
        self.assertIn("--network=bridge", self.commands[1][0])

    def test_large_serialized_cell_excludes_the_second_lane(self):
        self.assertFalse(self.together(self.checkout("one"), self.checkout("two"),
                                       first_options={"container_limits": ("memory=4g",)}))


class SweepTests(unittest.TestCase):
    def test_only_this_lanes_containers_and_volumes_are_removed(self):
        calls = []
        listed = {"ps": "act-CI-lane1-abc-Test-1\nact-CI-lane2-abc-Test-1\nmine-lane1-abc-x\n",
                  "volume": "act-CI-lane1-abc-Test-1-env\nact-toolcache\n"}

        def run(argv, **_kwargs):
            calls.append(argv[1:])
            return SimpleNamespace(returncode=0, stdout=listed.get(argv[1], ""), stderr="")

        with patch("sandbox.core._docker.docker_daemon_preflight", return_value={"ok": True}):
            lanes.sweep("lane1-abc", run=run)
        self.assertEqual([call for call in calls if "rm" in call],
                         [["rm", "-f", "-v", "act-CI-lane1-abc-Test-1"],
                          ["volume", "rm", "act-CI-lane1-abc-Test-1-env"]])

    def test_an_engine_that_does_not_answer_stops_nothing(self):
        with patch("sandbox.core._docker.docker_daemon_preflight", return_value={"ok": True}):
            lanes.sweep("lane1-abc", run=lambda *_a, **_k: (_ for _ in ()).throw(OSError("no docker")))


class NamedTests(LaneCase):
    def test_a_job_nobody_named_keeps_the_lock_whatever_it_holds(self):
        self.host = {"ci": {"side_by_side": ["other/ci.yml/test", "one/other.yml/test", "one/ci.yml/other",
                                             "one/ci.yml", "test", "*", ""]}}
        for workflow in (PLAIN, job(steps=[]), job(steps=[{"run": "make up"}]), job(services={"db": {}}),
                         {**PLAIN, "jobs": {**PLAIN["jobs"], "broken": None}}):
            self.assert_keeps_the_lock(self.checkout("one", workflow))
        for self.host in (None, {}, {"ci": None}, {"ci": {}}, {"ci": {"side_by_side": []}}):
            self.assert_keeps_the_lock(self.checkout("one"))

    def test_nothing_of_the_checkout_but_its_sandbox_config_is_opened(self):
        root = self.checkout("one", job(steps=[{"run": "bash up.sh"}]))
        for name in ("up.sh", "package.json", "Makefile"):
            os.mkfifo(root / name)  # Opening one would wait for ever.
        self.assert_gets_a_lane(root)

    def test_the_host_names_project_workflow_and_job(self):
        for name in ("one", "one-workspace-0123456789abcd"):
            self.host = {"ci": {"side_by_side": ["one/ci.yml/test"]}}
            self.assert_gets_a_lane(self.checkout(name))
        self.swept.clear()
        self.assert_keeps_the_lock(self.checkout("one-more"))
        self.host = {"ci": {"side_by_side": ["one*/ci.yml/test"]}}
        self.assert_gets_a_lane(self.checkout("one-more"))
        self.swept.clear()
        self.host = {"ci": {"side_by_side": ["one/*/test", "one/ci.yml/*"]}}
        self.assert_keeps_the_lock(self.checkout("one"))

    def test_only_a_star_stands_for_other_text(self):
        root = self.checkout("one")
        for pattern in ("on?/ci.yml/test", "[a-z]ne/ci.yml/test", "o[n]e/ci.yml/test"):
            self.host = {"ci": {"side_by_side": [pattern]}}
            self.assert_keeps_the_lock(root)

    def test_a_link_in_the_checkout_does_not_choose_the_lock(self):
        root, other = self.checkout("one"), self.checkout("other")
        for target in (other, ci.RUNTIME_DIR / ".ci-act", ci.RUNTIME_DIR / ".ci-act-2"):
            link = root / "ci-act"
            if link.is_symlink():
                link.unlink()
            link.symlink_to(target)
            self.locks.clear()
            self.assert_gets_a_lane(root)
            held = [Path(lock).resolve() for lock in self.locks]
            self.assertEqual(self.locks[0], ci.lanes.checkout_lock(ci.RUNTIME_DIR, root))
            self.assertEqual(self.locks[0].parent, ci.RUNTIME_DIR)
            self.assertNotIn(Path(target).resolve(), held[:1])
            self.assertNotIn(other.resolve(), held)

    def test_the_project_names_its_jobs(self):
        self.host = None
        root = self.checkout("one")
        for name in ("sandbox.config.json", ".config/sandbox/sandbox.config.json"):
            with self.subTest(name):
                self.swept.clear()
                self.write(root, name, {"ci": {"sideBySide": ["other"]}})
                self.assert_keeps_the_lock(root)
                self.write(root, name, {"ci": {"sideBySide": ["other", "test"]}})
                self.assert_gets_a_lane(root)
                (root / name).unlink()

    def test_a_list_that_cannot_be_read_names_nothing_and_says_so(self):
        from sandbox.config.local_file import LocalConfigError
        root, config = self.checkout("one"), "sandbox.config.json"
        for self.host in ({"ci": {"side_by_side": "one/ci.yml/test"}}, {"ci": {"side_by_side": True}},
                          {"ci": ["one/ci.yml/test"]}, {"ci": {"side_by_side": [1]}}):
            self.assert_keeps_the_lock(root, "ci.side_by_side in sandbox.local.yml is not a list of names")
        with patch("sandbox.config.local_file.read_local_config", side_effect=LocalConfigError("not valid YAML")):
            self.assert_keeps_the_lock(root, "not valid YAML")
        self.host = None
        for content, reason in (({"ci": {"sideBySide": True}}, "is not a list of names"), ("{", "cannot be read"),
                                (" " * (1024 * 1024 + 1), "is not a plain file")):
            self.write(root, config, content)
            self.assert_keeps_the_lock(root, reason)
        (root / config).unlink()
        for special in ("/dev/zero", self.write(self.base, "outside", "{}") or self.base / "outside"):
            (root / config).symlink_to(special)
            self.assert_keeps_the_lock(root, "is not a plain file")
            (root / config).unlink()
        os.mkfifo(root / config)
        self.assert_keeps_the_lock(root, "is not a plain file")


class RefusalTests(LaneCase):
    """A named job that cannot have a lane keeps the lock and says why."""

    def test_what_the_job_itself_says(self):
        php, node = {"uses": "shivammathur/setup-php@v2"}, {"uses": "actions/setup-node@v4"}
        for extra, reason in (({"services": {"db": {"image": "redis"}}}, "has services"),
                              ({"container": "node:22"}, "has a container of its own"),
                              ({"container": {"image": "node:22"}}, "has a container of its own"),
                              ({"uses": "./.github/workflows/other.yml"}, "is a reusable workflow"),
                              ({"steps": [php, node]}, "has a setup action after setup-php"),
                              ({"steps": [php, {"run": "x"}, {"uses": "pnpm/action-setup@v4"}]}, "after setup-php"),
                              ({"steps": None}, "cannot be read"), ({"steps": ["text"]}, "cannot be read"),
                              ({"needs": "missing"}, "cannot be read")):
            with self.subTest(reason=reason, extra=extra):
                self.assert_keeps_the_lock(self.checkout("one", job(**extra)), reason)
        self.assert_gets_a_lane(self.checkout("one", job(steps=[node, php, {"run": "npm test"}])))

    def test_a_job_it_needs_counts_too(self):
        workflow = job(needs=["first"])
        workflow["jobs"]["first"] = {"services": {"db": {}}, "steps": []}
        self.assert_keeps_the_lock(self.checkout("one", workflow), "job 'first' has services")
        del workflow["jobs"]["test"]["needs"]
        self.assert_gets_a_lane(self.checkout("one", workflow))

    def test_a_job_entry_that_is_not_a_mapping(self):
        for broken in (None, "text", ["a"]):
            root = self.checkout("one", {**PLAIN, "jobs": {**PLAIN["jobs"], "other": broken}})
            self.assert_keeps_the_lock(root, "job 'other' is not a mapping")

    def test_what_the_run_says(self):
        root = self.checkout("one")
        for options, reason in (({"runtime": "sandbox"}, "has a site or instance"),
                                ({"cells": 2}, "more cells in the same checkout"),
                                ({"container_limits": ("memory=4g",)}, "more than 3 GB"),
                                ({"container_limits": ("memory=3073m",)}, "more than 3 GB")):
            self.assert_keeps_the_lock(root, reason, **options)
        self.assert_gets_a_lane(root, container_limits=("memory=3g", "cpus=2"))
        self.swept.clear()
        self.assert_keeps_the_lock(self.checkout("one", {**PLAIN, "name": "x" * 41}), "longer than 40")

    def test_a_network_chosen_by_the_caller_or_the_host_is_not_replaced(self):
        root = self.checkout("one")
        _cmd, said = self.alone(root, extra_act_args=["--network=mine"])
        self.assertIn("its network is already chosen", said)
        for name in (".actrc", "config/act/actrc"):
            self.write(self.base, name, "--network=confined\n")
            self.assert_keeps_the_lock(root, "its network is already chosen")
            (self.base / name).unlink()


if __name__ == "__main__":
    unittest.main()
