"""Cells that share nothing run beside each other; all others still wait for one lock."""
from __future__ import annotations

import json
import tempfile
import threading
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import yaml

import sandbox.commands.ci as ci

PLAIN = {"name": "CI", "on": "push", "jobs": {"test": {
    "runs-on": "ubuntu-latest",
    "steps": [{"uses": "actions/checkout@v4"}, {"run": "npm ci && npm test"}]}}}
SCRIPTS = {"test": "vitest run"}


def job(**extra) -> dict:
    return {**PLAIN, "jobs": {"test": {**PLAIN["jobs"]["test"], **extra}}}


class LaneCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base, self.swept = Path(directory.name).resolve(), []
        for patcher in (patch.object(ci, "RUNTIME_DIR", self.base / "runtime"),
                        patch.object(ci, "_act_binary", return_value="act"),
                        patch("sandbox.ci.lanes.sweep", self.swept.append, create=True),
                        patch.object(ci, "_core", return_value=SimpleNamespace(project_lock=self.lock))):
            patcher.start()
            self.addCleanup(patcher.stop)

    @contextmanager
    def lock(self, root):
        from sandbox.project_registry.lifecycle import project_writer
        with project_writer(root, self.base / "runtime" / "locks"):
            yield

    def checkout(self, name: str, workflow: dict = PLAIN) -> Path:
        root = self.base / name
        root.mkdir(exist_ok=True)
        (root / "ci.yml").write_text(yaml.safe_dump(workflow))
        self.write(root, "package.json", {"scripts": SCRIPTS})
        return root

    @staticmethod
    def write(root: Path, name: str, content: object) -> None:
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(content if isinstance(content, str) else json.dumps(content))

    def cell(self, root: Path, **options) -> dict:
        return ci._run_cell_with_act({}, {"cell": {}, "job_id": "test"}, root, root / "ci.yml",
                                     root / "secrets.env", False, 30, runtime="none", **options)

    def together(self, *roots, **options) -> bool:
        """Whether act ran for both checkouts at the same time."""
        meeting, met, self.commands = threading.Barrier(2), [], []

        def run(cmd, **_kwargs):
            self.commands.append((cmd, yaml.safe_load(Path(cmd[cmd.index("-W") + 1]).read_text())))
            try:
                meeting.wait(timeout=2)
                met.append(True)
            except threading.BrokenBarrierError:
                pass
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        with patch("sandbox.ci.act.run", side_effect=run):
            threads = [threading.Thread(target=self.cell, args=(root,), kwargs=options) for root in roots]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(30)
        self.assertEqual(len(self.commands), 2)
        return len(met) == 2


class SideBySideTests(LaneCase):
    def test_two_plain_cells_run_together_with_names_and_networks_of_their_own(self):
        self.assertTrue(self.together(self.checkout("one"), self.checkout("two")))
        names = {workflow["jobs"]["test"]["name"] for _cmd, workflow in self.commands}
        self.assertEqual(len(names), 2)
        for cmd, _workflow in self.commands:
            self.assertIn("--network=bridge", cmd)
            self.assertIn("--no-cache-server", cmd)
            self.assertFalse(Path(cmd[cmd.index("-W") + 1]).exists())
        self.assertEqual(sum("--action-cache-path" in cmd for cmd, _workflow in self.commands), 1)

    def test_a_run_finds_what_a_killed_run_of_its_lane_left(self):
        from sandbox.ci import lanes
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

    def test_cells_that_may_touch_the_host_run_one_at_a_time_as_before(self):
        workflow = job(services={"db": {"image": "postgres", "ports": ["5433:5432"]}})
        self.assertFalse(self.together(self.checkout("one", workflow), self.checkout("two", workflow)))
        for cmd, run_workflow in self.commands:
            self.assertNotIn("--network=bridge", cmd)
            self.assertNotIn("--no-cache-server", cmd)
            self.assertEqual(run_workflow, yaml.safe_load(yaml.safe_dump(workflow)))

    def test_the_second_lane_shares_no_cache_with_the_first(self):
        from sandbox.ci import lanes
        self.assertEqual(lanes.act_options(0), ["--network=bridge", "--no-cache-server"])
        second = lanes.act_options(1)
        self.assertTrue(second[second.index("--action-cache-path") + 1].endswith("act-lane-2"))
        self.assertIn("RUNNER_TOOL_CACHE=/opt/hostedtoolcache/lane-2", second)
        self.assertFalse([item for item in lanes.act_options(1, as_runner=True) if "TOOL" in item])

    def test_cells_of_one_checkout_never_run_together(self):
        root = self.checkout("one")
        self.assertFalse(self.together(root, root))

    def test_a_cell_with_more_memory_than_usual_runs_alone(self):
        self.assertFalse(self.together(self.checkout("one"), self.checkout("two"),
                                       container_limits=("memory=5g",)))

    def test_a_large_cell_waits_for_the_second_lane_too(self):
        from sandbox.ci import lanes
        with lanes.free_lane(ci.RUNTIME_DIR) as first, lanes.free_lane(ci.RUNTIME_DIR) as second:
            self.assertEqual((first, second), (0, 1))
        entered = threading.Event()

        def large():
            with ci._act_lane(ci._core(), False, ("memory=5g",)):
                entered.set()

        with self.lock(ci.RUNTIME_DIR / lanes.LANES[1]):
            thread = threading.Thread(target=large)
            thread.start()
            self.assertFalse(entered.wait(0.5))
        self.assertTrue(entered.wait(10))
        thread.join(10)


class SweepTests(unittest.TestCase):
    def test_only_this_lanes_containers_and_volumes_are_removed(self):
        from sandbox.ci import lanes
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
        from sandbox.ci import lanes
        with patch("sandbox.core._docker.docker_daemon_preflight", return_value={"ok": True}):
            lanes.sweep("lane1-abc", run=lambda *_a, **_k: (_ for _ in ()).throw(OSError("no docker")))


class SharesNothingTests(LaneCase):
    def shares_nothing(self, workflow: dict = PLAIN, files: dict | None = None, **options) -> bool:
        from sandbox.ci import lanes
        root = self.checkout("one")
        for name, content in (files or {}).items():
            self.write(root, name, content)
        return lanes.shares_nothing(workflow, "test", root, **options)

    def runs(self, script: str, files: dict | None = None) -> bool:
        return self.shares_nothing(job(steps=[{"run": script}]), files)

    def test_what_a_job_may_not_have(self):
        self.assertTrue(self.shares_nothing())
        for extra in ({"services": {"db": {"image": "redis"}}},
                      {"container": {"image": "node:22", "options": "--privileged"}},
                      {"container": {"image": "node:22", "volumes": ["/var:/var"]}},
                      {"container": "docker:dind"},
                      {"env": {"API": "http://localhost:8080"}},
                      {"env": {"NODE_OPTIONS": "--require ./x.js"}},
                      {"steps": [{"uses": "docker/build-push-action@v6"}]},
                      {"steps": [{"uses": "actions/cache/restore@v4"}]},
                      {"steps": [{"uses": "actions/github-script@v7"}]},
                      {"steps": [{"uses": "./.github/actions/own"}]},
                      {"steps": [{"run": "npm test", "shell": "python"}]},
                      {"steps": [{"run": "npm test", "working-directory": "../other"}]}):
            self.assertFalse(self.shares_nothing(job(**extra)), extra)
        self.assertFalse(self.shares_nothing({**PLAIN, "env": {"DOCKER_HOST": "tcp://x"}}))
        self.assertFalse(self.shares_nothing({**PLAIN, "name": "x" * 41}))
        self.assertFalse(self.shares_nothing(act_args=("--network=mine",)))

    def test_only_commands_it_knows(self):
        for script in ("npm ci\nnpm run test -- --run", "npx tsc --noEmit && npx vitest run",
                       'if [ "$A" = 1 ]; then echo "$(cat x | wc -l)" > out; else exit 1; fi',
                       "find . -name '*.php' -print0 | xargs -0 -n1 php -l > /tmp/log 2>&1 || (cat /tmp/log; exit 1)",
                       "curl -fsSL https://getcomposer.org/installer -o /tmp/composer-setup.php",
                       "echo done # make up", "echo 'make; up'", "echo $((a - b))"):
            self.assertTrue(self.runs(script), script)
        for script in ("make", "make test", "just up", "task up", "vendor/bin/sail up", "sail up", "ddev start",
                       "kind create cluster", "sudo dockerd &", "sudo apt-get install -y x", "docker compose up -d",
                       "curl http://localhost:8080", "curl localhost:8080", "curl http://127.0.0.1:8080/",
                       "curl $WP_BASE_URL", "npx playwright test", "npx wp-env start",
                       "npm test --workspaces", "npm test -w a", "npm --prefix ../x ci", "npm run nothing --prefix=x",
                       "bash -c 'make up'", "bash missing.sh", "cd x && npm test", "python3 up.py", "php up.php",
                       "node -e 'x'", "$TOOL up", "eval make", "PATH=./bin:$PATH npm test"):
            self.assertFalse(self.runs(script), script)

    def test_a_command_hidden_in_other_syntax_is_seen(self):
        for script in ('echo "$(make up)"', "echo $(make up)", 'echo "\\\\$(make up)"', "echo `make up`",
                       'echo "`make up`"', "true && (make up)", "true | make up", "true\nmake up", "true & make up",
                       "true \\\n && make up", "if make up; then true; fi", "! make up", "A=1 make up",
                       'echo "${A:-$(make up)}"', "echo $((make up); true)", "cat x | xargs -n1 make",
                       "bash <<E\nmake up\nE", "cat <(make up)", "up() { make up; }", "echo > x; make up",
                       "echo 'a' \"b\" 2>&1; make up", "find . -exec make up ';'", "case x in x) make up;; esac",
                       "echo ${{ matrix.x }}", 'echo "unbalanced'):
            self.assertFalse(self.runs(script), script)
        self.assertTrue(self.runs('echo "\\$x"'))

    def test_scripts_are_followed(self):
        docker = "import { execSync } from 'node:child_process';\nexecSync('docker run x');\n"
        quiet = "import { readFileSync } from 'node:fs';\n"
        self.assertTrue(self.runs("node a.mjs", {"a.mjs": quiet + "import './b.mjs';\n", "b.mjs": quiet}))
        self.assertTrue(self.runs("bash up.sh", {"up.sh": "# make up\nnpm ci\n"}))
        self.assertFalse(self.runs("node a.mjs", {"a.mjs": "import './b.mjs';\n", "b.mjs": docker}))
        self.assertFalse(self.runs("node a.mjs", {"a.mjs": "import x from 'unknown-package';\n"}))
        self.assertFalse(self.runs("node a.mjs", {"a.mjs": "await import(name);\n"}))
        self.assertFalse(self.runs("node a.mjs", {"a.mjs": "fetch('http://localhost:8080');\n"}))
        self.assertFalse(self.runs("bash up.sh", {"up.sh": "npm ci\nmake up\n"}))
        self.assertFalse(self.runs("./up.sh", {"up.sh": "#!/usr/bin/env python3\n"}))
        self.assertFalse(self.runs("composer install", {"composer.json": {"scripts": {"post-install-cmd": "make"}}}))
        self.assertTrue(self.runs("composer install --no-dev", {"composer.json": {}}))

    def test_only_the_package_scripts_the_job_runs_are_read(self):
        scripts = {**SCRIPTS, "deploy": "make up", "all": "npm run deploy"}
        self.assertTrue(self.shares_nothing(files={"package.json": {"scripts": scripts}}))
        for script in ("npm run deploy", "npm run all", "yarn all", "yarn unknown"):
            self.assertFalse(self.runs(script, {"package.json": {"scripts": scripts}}), script)
        self.assertTrue(self.runs("npm run unknown || true"))
        for more in ({"scripts": {**scripts, "postinstall": "make up"}}, {"scripts": {**scripts, "pretest": "make up"}},
                     {"scripts": scripts, "workspaces": ["packages/*"]}):
            self.assertFalse(self.shares_nothing(files={"package.json": more}), more)
        self.assertFalse(self.shares_nothing(files={".npmrc": "workspaces=true\n"}))

    def test_tests_that_use_the_site_or_the_engine_keep_the_lock(self):
        for name in ("vitest.config.ts", "tests/config.php", "src/a.test.ts"):
            with self.subTest(name):
                files = {name: "baseURL: process.env.WP_BASE_URL"}
                self.assertFalse(self.shares_nothing(files=files))
                self.write(self.base / "one", name, "")
        self.assertFalse(self.shares_nothing(files={
            "vitest.config.ts": "setupFiles: ['./other/setup.ts']",
            "other/setup.ts": "new Docker('/var/run/docker.sock')"}))

    def test_a_setup_action_after_setup_php_would_share_a_tool_cache(self):
        php, node = {"uses": "shivammathur/setup-php@v2"}, {"uses": "actions/setup-node@v4"}
        self.assertTrue(self.shares_nothing(job(steps=[node, php, {"run": "npm test"}])))
        self.assertFalse(self.shares_nothing(job(steps=[php, node, {"run": "npm test"}])))

    def test_a_project_can_opt_out(self):
        for name in ("sandbox.config.json", ".config/sandbox/sandbox.config.json"):
            with self.subTest(name):
                self.assertTrue(self.shares_nothing(files={name: {"ci": {"sideBySide": True}}}))
                self.assertFalse(self.shares_nothing(files={name: {"ci": {"sideBySide": False}}}))
                self.assertFalse(self.shares_nothing(files={name: "not json"}))
                (self.base / "one" / name).unlink()

    def test_a_needed_job_counts_too(self):
        workflow = job(needs="first")
        workflow["jobs"]["first"] = {"steps": [{"run": "make up"}]}
        self.assertFalse(self.shares_nothing(workflow))

    def test_a_workflow_it_cannot_read_keeps_the_lock(self):
        self.assertFalse(self.shares_nothing({"jobs": {}}))
        for broken in (None, "text", ["a"]):
            workflow = {**PLAIN, "jobs": {**PLAIN["jobs"], "other": broken}}
            self.assertFalse(self.shares_nothing(workflow), broken)
        root = self.checkout("one", {**PLAIN, "jobs": {**PLAIN["jobs"], "other": None}})
        with patch("sandbox.ci.act.run", return_value=SimpleNamespace(returncode=0, stdout="", stderr="")):
            self.assertEqual(self.cell(root)["status"], "passed")


if __name__ == "__main__":
    unittest.main()
