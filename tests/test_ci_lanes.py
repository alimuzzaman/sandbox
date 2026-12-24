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


def job(**extra) -> dict:
    return {**PLAIN, "jobs": {"test": {**PLAIN["jobs"]["test"], **extra}}}


class LaneCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name)
        for patcher in (patch.object(ci, "RUNTIME_DIR", self.base / "runtime"),
                        patch.object(ci, "_act_binary", return_value="act"),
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
        return root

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


class SharesNothingTests(LaneCase):
    def shares_nothing(self, workflow: dict = PLAIN, **options) -> bool:
        from sandbox.ci import lanes
        return lanes.shares_nothing(workflow, "test", self.checkout("one"), **options)

    def test_what_a_job_may_not_have(self):
        self.assertTrue(self.shares_nothing())
        for extra in ({"services": {"db": {"image": "redis"}}},
                      {"container": {"image": "node:22", "options": "--privileged"}},
                      {"container": {"image": "node:22", "volumes": ["/var:/var"]}},
                      {"steps": [{"uses": "docker/build-push-action@v6"}]},
                      {"steps": [{"uses": "actions/cache/restore@v4"}]},
                      {"steps": [{"uses": "./.github/actions/own"}]},
                      {"steps": [{"run": "docker compose up -d"}]},
                      {"steps": [{"run": "curl $WP_BASE_URL"}]},
                      {"steps": [{"run": "npx playwright test"}]}):
            self.assertFalse(self.shares_nothing(job(**extra)), extra)
        self.assertFalse(self.shares_nothing({**PLAIN, "env": {"DOCKER_HOST": "tcp://x"}}))
        self.assertFalse(self.shares_nothing(act_args=("--network=mine",)))
        self.assertFalse(self.shares_nothing({"jobs": {}}))

    def test_a_needed_job_counts_too(self):
        workflow = job(needs="first")
        workflow["jobs"]["first"] = {"steps": [{"run": "docker build ."}]}
        self.assertFalse(self.shares_nothing(workflow))

    def test_only_the_package_scripts_the_job_runs_are_read(self):
        root = self.checkout("one")
        scripts = {"test": "vitest run", "deploy": "node deploy.mjs", "check": "bash check.sh"}
        (root / "package.json").write_text(json.dumps({"scripts": scripts}))
        (root / "deploy.mjs").write_text("execSync('docker exec web ls')\n")
        (root / "check.sh").write_text("# docker compose up is not needed\nnode deploy.mjs\n")
        self.assertTrue(self.shares_nothing())
        for command in ("npm run deploy", "npm run check"):
            self.assertFalse(self.shares_nothing(job(steps=[{"run": command}])), command)
        (root / "package.json").write_text(json.dumps({"scripts": {**scripts, "postinstall": "node deploy.mjs"}}))
        self.assertFalse(self.shares_nothing())


if __name__ == "__main__":
    unittest.main()
