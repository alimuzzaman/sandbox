"""Resource probe resilience (feedback 3e3f85fe, xspeed-dev 2026-12-07).

A probe killed at its deadline used to leave only the first capacity-only
envelope, so every finished category was lost; ``docker inspect --size`` on
every container could spend a short budget before images, build cache and
the deployment roots were read; and the control server killed any probe
asked for more than 900 seconds.

The ``_resource_contract`` tests need the MCP venv:

    mcp/wp-server/.venv/bin/python -m unittest tests.test_remote_resource_probe_resilience
"""
from __future__ import annotations

import io
import json
import math
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from sandbox.resources.remote import _program, _salvage_payload

ROOT = Path(__file__).resolve().parent.parent


class Killed(BaseException):
    """Stands in for the server's kill: nothing in the probe catches it."""


LIFECYCLE_OUTCOMES = [
    {"category": "instance_registry", "status": "complete"},
    {"category": "job_registry", "status": "complete"},
]

CONTAINER = {
    "Id": "c" * 64,
    "Name": "/sandbox-site-web-1",
    "SizeRw": 4096,
    "State": {"Running": True},
    "Config": {"Labels": {"com.docker.compose.project": "sandbox-site"}},
    "Mounts": [],
}


class ProbeHarness(unittest.TestCase):
    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.home = Path(self._temp.name) / "sandbox"
        (self.home / "runtime").mkdir(parents=True)
        (self.home / "deploy-src").mkdir()

    def tearDown(self):
        self._temp.cleanup()

    def namespace(self, **request):
        payload = {
            "action": "observe", "thorough": False, "budget_seconds": 30,
            "managed_host": True, "remote_name": "remote-a", "reclaim": False,
        }
        payload.update(request)
        source = _program(payload).split("\nACTIONS = {", 1)[0]
        namespace = {}
        with mock.patch.dict(os.environ, {"SANDBOX_HOME": str(self.home)}), \
                redirect_stdout(io.StringIO()):
            exec(source, namespace)
        self.lines = []
        namespace["emit"] = lambda value: self.lines.append(
            json.dumps(value, separators=(",", ":")),
        )
        namespace["load_workspace_projection"] = lambda: None
        namespace["lifecycle_evidence"] = lambda _projection=None: (
            {}, set(), {}, [], [], True, True, [dict(item) for item in LIFECYCLE_OUTCOMES],
        )
        namespace["docker_inventory"] = lambda: ({
            "containers": [dict(CONTAINER)], "volumes": [], "networks": [],
            "images": [], "build_cache": [],
        }, [
            {"category": "docker_containers", "status": "complete"},
            {"category": "docker_volumes", "status": "complete"},
            {"category": "docker_networks", "status": "complete"},
            {"category": "docker_images", "status": "complete"},
            {"category": "docker_build_cache", "status": "complete"},
        ])
        for name, category in (
            ("docker_storage_resources", "docker_storage"),
            ("host_capacity_resources", "host_filesystem"),
        ):
            namespace[name] = (
                lambda _thorough, category=category:
                ([], [{"category": category, "status": "not_measured"}])
            )
        return namespace

    def salvaged(self, truncated_tail=True):
        stdout = "\n".join(self.lines)
        if truncated_tail:
            # The kill usually lands mid-write.
            stdout += '\n{"identity":"half-writ'
        return _salvage_payload(stdout)

    @staticmethod
    def categories(payload):
        return {item["category"]: item for item in payload["category_outcomes"]}


class ProgressiveCheckpointTests(ProbeHarness):
    def test_kill_before_any_step_finishes_stays_capacity_only(self):
        namespace = self.namespace()

        def stall():
            raise Killed()

        namespace["load_workspace_projection"] = stall
        with self.assertRaises(Killed):
            namespace["scan"]()
        payload = self.salvaged()
        self.assertEqual(payload["stage"], "envelope")
        self.assertEqual(payload["resources"], [])
        self.assertEqual(payload["category_outcomes"], [{
            "category": "remote_probe", "status": "partial",
            "reason": "probe_incomplete_capacity_only",
            "phase": "workspace_ownership",
        }])
        self.assertGreater(payload["capacity"]["total_bytes"], 0)

    def test_kill_in_docker_inventory_keeps_lifecycle_and_ownership(self):
        namespace = self.namespace()

        def stall():
            raise Killed()

        namespace["docker_inventory"] = stall
        with self.assertRaises(Killed):
            namespace["scan"]()
        payload = self.salvaged()
        outcomes = self.categories(payload)
        self.assertEqual(outcomes["remote_probe"], {
            "category": "remote_probe", "status": "partial",
            "reason": "probe_incomplete_in_docker_inventory",
            "phase": "docker_inventory",
        })
        self.assertEqual(outcomes["instance_registry"]["status"], "complete")
        self.assertEqual(outcomes["job_registry"]["status"], "complete")
        self.assertEqual(outcomes["workspace_ownership"]["status"], "unavailable")
        self.assertNotIn("docker_containers", outcomes)
        self.assertGreater(payload["capacity"]["total_bytes"], 0)

    def test_kill_in_deploy_worktrees_keeps_engine_rows_and_names_the_step(self):
        (self.home / "deploy-src" / "site-workspace-1").mkdir()
        namespace = self.namespace()

        def stall(*_args, **_kwargs):
            raise Killed()

        namespace["size"] = stall
        with self.assertRaises(Killed):
            namespace["scan"]()
        payload = self.salvaged()
        outcomes = self.categories(payload)
        self.assertEqual(outcomes["remote_probe"]["phase"], "deploy_worktrees")
        self.assertEqual(
            outcomes["remote_probe"]["reason"],
            "probe_incomplete_in_deploy_worktrees",
        )
        for category in ("docker_containers", "docker_images", "docker_build_cache",
                         "instance_registry", "workspace_ownership"):
            self.assertIn(category, outcomes)
        self.assertNotIn("deploy_worktrees", outcomes)
        containers = [item for item in payload["resources"] if item["kind"] == "container"]
        self.assertEqual(len(containers), 1)
        self.assertEqual(containers[0]["size_state"], "measured")
        self.assertEqual(containers[0]["size_bytes"], 4096)

    def test_kill_in_last_step_keeps_every_finished_category(self):
        (self.home / "deploy-src" / "site-workspace-1").mkdir()
        namespace = self.namespace(reclaim=True)

        def stall(*_args, **_kwargs):
            raise Killed()

        namespace["reclaim_inventory"] = stall
        with self.assertRaises(Killed):
            namespace["scan"]()
        payload = self.salvaged()
        outcomes = self.categories(payload)
        self.assertEqual(outcomes["remote_probe"]["phase"], "reclaim_inventory")
        for category in ("deploy_worktrees", "sandbox_runtime", "job_artifacts",
                         "docker_storage", "host_filesystem"):
            self.assertIn(category, outcomes)
        kinds = {item["kind"] for item in payload["resources"]}
        self.assertLessEqual({"container", "worktree"}, kinds)

    def test_finished_probe_still_ends_with_the_final_record(self):
        namespace = self.namespace()
        output = namespace["scan"]()
        output["stage"] = "final"
        namespace["emit"](output)
        payload = self.salvaged(truncated_tail=False)
        self.assertEqual(payload["stage"], "final")
        self.assertNotIn("remote_probe", self.categories(payload))

    def test_failure_record_carries_progress_from_before_docker(self):
        # The probe's failure handler reads PROGRESS; lifecycle evidence now
        # reaches it before the engine inventory starts.
        namespace = self.namespace()

        def boom():
            raise RuntimeError("daemon gone")

        namespace["docker_inventory"] = boom
        with self.assertRaises(RuntimeError):
            namespace["scan"]()
        _resources, outcomes = namespace["PROGRESS"]
        self.assertEqual(
            {item["category"] for item in outcomes},
            {"instance_registry", "job_registry", "workspace_ownership"},
        )


class SalvageOrderTests(unittest.TestCase):
    @staticmethod
    def line(stage, marker):
        return json.dumps({
            "stage": stage, "identity": "id", "capacity": {}, "marker": marker,
            "resources": [], "category_outcomes": [],
        })

    def test_newest_checkpoint_wins_over_older_ones(self):
        stdout = "\n".join((
            self.line("envelope", 1), self.line("envelope", 2),
            self.line("envelope", 3), '{"identity":"trunc',
        ))
        self.assertEqual(_salvage_payload(stdout)["marker"], 3)

    def test_error_and_final_records_still_outrank_checkpoints(self):
        stdout = "\n".join((
            self.line("envelope", 1), self.line("error", 2), self.line("envelope", 3),
        ))
        self.assertEqual(_salvage_payload(stdout)["marker"], 2)
        stdout = "\n".join((
            self.line("envelope", 1), self.line("final", 2), "noise",
        ))
        self.assertEqual(_salvage_payload(stdout)["marker"], 2)

    def test_nothing_usable_is_none(self):
        self.assertIsNone(_salvage_payload('noise\n{"identity":"tr'))
        self.assertIsNone(_salvage_payload(""))


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now


class ContainerSizeBudgetTests(ProbeHarness):
    def engine_namespace(self, containers, size_seconds, *, budget_left=10.0):
        source = _program({
            "action": "observe", "thorough": False, "budget_seconds": 30,
            "managed_host": True, "remote_name": "remote-a",
        }).split("\nACTIONS = {", 1)[0]
        fresh = {}
        with mock.patch.dict(os.environ, {"SANDBOX_HOME": str(self.home)}), \
                redirect_stdout(io.StringIO()):
            exec(source, fresh)
        clock = FakeClock()
        fresh["time"] = SimpleNamespace(monotonic=clock.monotonic)
        fresh["DEADLINE"] = clock.now + budget_left
        ids = ["%064x" % index for index in range(containers)]
        calls = []

        def run(argv, timeout):
            calls.append((tuple(argv), timeout))
            if argv == ["docker", "ps", "-aq"]:
                return 0, "\n".join(ids), ""
            if argv[:2] == ["docker", "inspect"] and "--size" in argv:
                clock.now += min(size_seconds, timeout)
                if size_seconds > timeout:
                    return 124, "", "timed out"
                batch = argv[5:]
                return 0, "\n".join(item + " 2048" for item in batch), ""
            if argv[:2] == ["docker", "inspect"]:
                clock.now += 0.05
                return 0, json.dumps([
                    {"Id": item, "Name": "/n" + item[-4:], "State": {"Running": False},
                     "Config": {"Labels": {}}, "Mounts": []}
                    for item in argv[2:]
                ]), ""
            if argv[:2] == ["docker", "buildx"]:
                return 0, "", ""
            return 0, "", ""

        fresh["run"] = run
        return fresh, clock, calls

    def test_metadata_first_and_sizes_last(self):
        fresh, _clock, calls = self.engine_namespace(12, 0.1)
        inventory, outcomes = fresh["docker_inventory"]()
        argvs = [argv for argv, _timeout in calls]
        sized = [index for index, argv in enumerate(argvs) if "--size" in argv]
        later = [index for index, argv in enumerate(argvs)
                 if argv[:2] in (("docker", "image"), ("docker", "buildx"))]
        self.assertTrue(sized)
        self.assertLess(max(later), min(sized))
        self.assertFalse(any(
            "--size" in argv for argv in argvs
            if argv[:2] == ("docker", "inspect") and "--format={{.Id}} {{json .SizeRw}}" not in argv
        ))
        self.assertEqual(fresh["CONTAINER_SIZE_STATE"], "complete")
        self.assertTrue(all(row["SizeRw"] == 2048 for row in inventory["containers"]))
        status = {item["category"]: item["status"] for item in outcomes}
        self.assertEqual(status["docker_containers"], "complete")

    def test_slow_size_walk_leaves_budget_for_later_categories(self):
        fresh, clock, _calls = self.engine_namespace(
            114, 2.0, budget_left=10.0,
        )
        inventory, outcomes = fresh["docker_inventory"]()
        status = {item["category"]: item["status"] for item in outcomes}
        # Engine metadata stays complete: sizes are reporting, not ownership.
        for category in ("docker_containers", "docker_volumes", "docker_networks",
                         "docker_images", "docker_build_cache"):
            self.assertEqual(status[category], "complete", category)
        self.assertEqual(len(inventory["containers"]), 114)
        self.assertEqual(fresh["CONTAINER_SIZE_STATE"], "timed_out")
        sized = [row for row in inventory["containers"] if "SizeRw" in row]
        self.assertTrue(0 < len(sized) < 114)
        # At least half the remaining budget is still there for the
        # deployment roots and job artifacts.
        self.assertGreaterEqual(fresh["DEADLINE"] - clock.now, 5.0)

    def test_unsized_containers_report_timed_out_not_zero(self):
        namespace = self.namespace()
        row = dict(CONTAINER)
        row.pop("SizeRw")
        namespace["docker_inventory"] = lambda: ({
            "containers": [row], "volumes": [], "networks": [], "images": [],
            "build_cache": [],
        }, [{"category": "docker_containers", "status": "complete"}])
        namespace["CONTAINER_SIZE_STATE"] = "timed_out"
        output = namespace["scan"]()
        container = next(item for item in output["resources"] if item["kind"] == "container")
        self.assertEqual(container["size_state"], "timed_out")
        self.assertIsNone(container["size_bytes"])
        self.assertEqual(container["reclaimable_bytes"], 0)

    def test_targeted_revalidation_sizes_only_the_target(self):
        fresh, _clock, calls = self.engine_namespace(30, 0.1)
        fresh["REQUEST"] = dict(fresh["REQUEST"], target_kind="container",
                                target_locator="%064x" % 7)
        inventory, _outcomes = fresh["docker_inventory"]()
        sized_args = [argv for argv, _timeout in calls if "--size" in argv]
        self.assertEqual(len(sized_args), 1)
        self.assertEqual(sized_args[0][5:], ("%064x" % 7,))
        self.assertEqual(
            [row["Id"] for row in inventory["containers"] if "SizeRw" in row],
            ["%064x" % 7],
        )


MCP_DIR = ROOT / "mcp" / "wp-server"
try:
    sys.path.insert(0, str(MCP_DIR))
    os.environ.setdefault("SANDBOX_ROOT", str(ROOT))
    import server  # noqa: E402
    SERVER_SKIP = None
except ImportError as exc:  # CLI venv lacks the MCP dependencies.
    server = None
    SERVER_SKIP = f"MCP server dependencies unavailable: {exc}"


@unittest.skipIf(server is None, SERVER_SKIP or "")
class ResourceContractBudgetTests(unittest.TestCase):
    def contract(self, budget, action="observe"):
        envelope = json.dumps({
            "stage": "final", "identity": "id", "capacity": {},
            "resources": [], "category_outcomes": [],
        })
        with mock.patch("sandbox.resources.remote.LocalProbeAdapter") as adapter:
            adapter.return_value._run.return_value = mock.Mock(stdout=envelope)
            result = server._resource_contract({
                "action": action, "budget_seconds": budget,
            })
        return result, adapter.return_value._run.call_args

    def test_long_budgets_get_their_full_time(self):
        for budget in (1000, 1800, 3600):
            with self.subTest(budget=budget):
                result, call = self.contract(budget)
                self.assertEqual(call.args[1], budget + 2)
                self.assertEqual(result["result"]["stage"], "final")

    def test_mutation_keeps_its_longer_grace(self):
        _result, call = self.contract(1200, action="reclaim")
        self.assertEqual(call.args[1], 1208)

    def test_short_budget_is_unchanged(self):
        _result, call = self.contract(15)
        self.assertEqual(call.args[1], 17)

    def test_invalid_and_excessive_budgets_are_refused_before_the_probe(self):
        for budget in (0, -1, math.inf, math.nan, "soon", 3601, 1e9):
            with self.subTest(budget=budget):
                with mock.patch("sandbox.resources.remote.LocalProbeAdapter") as adapter:
                    with self.assertRaises(ValueError):
                        server._resource_contract({
                            "action": "observe", "budget_seconds": budget,
                        })
                adapter.assert_not_called()


if __name__ == "__main__":
    unittest.main()
