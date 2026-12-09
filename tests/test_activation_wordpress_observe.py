"""The wake gateway reads a WordPress route as ready, asleep or unknown from Docker.

Regression: `sb activation` called ``_instance_running`` on the legacy
``sandbox_core`` module, which lacks it, so every WordPress route read
``unknown``: the gateway registered them in error and never suspended them.
A Docker outage must still read ``unknown``, never ``asleep``.
"""
import ast
import json
import subprocess
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from sandbox.commands.activation import observe_wordpress_route
from sandbox.core import _instances

ROOT = Path(__file__).resolve().parents[1]


def _rows(*rows):
    return "\n".join(json.dumps(row) for row in rows) + "\n"


class ObserveWordPressRoute(unittest.TestCase):
    def observe(self, *, stdout="", returncode=0, error=None, remote_only=False, instance="demo",
                entry=None):
        compose = mock.Mock(side_effect=error) if error else mock.Mock(
            return_value=SimpleNamespace(returncode=returncode, stdout=stdout, stderr=""))
        with mock.patch.object(_instances, "compose", compose), \
                mock.patch.object(_instances, "registry_find_instance", return_value=entry), \
                mock.patch.object(_instances, "local_runtime_remote_only", return_value=remote_only):
            state = observe_wordpress_route(SimpleNamespace(instance=instance))
        return state, compose

    def test_a_running_wp_container_is_ready(self):
        state, compose = self.observe(stdout=_rows({"Service": "db", "State": "running"},
                                                   {"Service": "wp", "State": "running"}))
        self.assertEqual(state, "ready")
        self.assertIn("-a", compose.call_args.args)
        self.assertEqual(compose.call_args.kwargs["timeout"], 5.0)

    def test_a_stopped_wp_container_is_asleep(self):
        for wp_state in ("exited", "created"):
            with self.subTest(state=wp_state):
                state, _ = self.observe(stdout=_rows({"Service": "wp", "State": wp_state}))
                self.assertEqual(state, "asleep")

    def test_a_one_off_wp_container_is_not_the_site(self):
        oneoff = {"Service": "wp", "State": "running",
                  "Labels": "com.docker.compose.oneoff=True,com.docker.compose.service=wp"}
        state, _ = self.observe(stdout=_rows(oneoff, {"Service": "wp", "State": "exited",
                                                       "Labels": "com.docker.compose.oneoff=False"}))
        self.assertEqual(state, "asleep")
        state, _ = self.observe(stdout=_rows({**oneoff, "State": "exited"}))
        self.assertEqual(state, "unknown")

    def test_a_json_array_listing_is_read_too(self):
        state, _ = self.observe(stdout=json.dumps([{"Service": "wp", "State": "running"}]))
        self.assertEqual(state, "ready")

    def test_anything_docker_did_not_prove_is_unknown(self):
        cases = {
            "engine error": dict(returncode=1),
            "timeout": dict(error=subprocess.TimeoutExpired(["docker"], 5)),
            "no docker": dict(error=OSError("docker missing")),
            "no wp container": dict(stdout=_rows({"Service": "db", "State": "exited"})),
            "paused": dict(stdout=_rows({"Service": "wp", "State": "paused"})),
            "garbage": dict(stdout="not json\n"),
            "remote-only controller": dict(remote_only=True),
            "compose refused through die()": dict(error=SystemExit(1)),
            "no instance": dict(instance=""),
        }
        for label, kwargs in cases.items():
            with self.subTest(case=label):
                state, _ = self.observe(**kwargs)
                self.assertEqual(state, "unknown")

    def test_a_rexenv_instance_is_unknown_without_asking_docker(self):
        state, compose = self.observe(entry={"wordpress_runtime": {"mode": "owned_native",
                                                                   "adapter": "rexenv"}})
        self.assertEqual(state, "unknown")
        compose.assert_not_called()

    def test_instance_running_keeps_its_answer(self):
        with mock.patch.object(_instances, "compose", return_value=SimpleNamespace(
                returncode=0, stdout=_rows({"Service": "wp", "State": "running"}), stderr="")), \
                mock.patch.object(_instances, "registry_find_instance", return_value=None), \
                mock.patch.object(_instances, "local_runtime_remote_only", return_value=False):
            self.assertTrue(_instances._instance_running("demo"))
        with mock.patch.object(_instances, "compose", return_value=SimpleNamespace(
                returncode=0, stdout=_rows({"Service": "wp", "State": "exited"}), stderr="")), \
                mock.patch.object(_instances, "registry_find_instance", return_value=None), \
                mock.patch.object(_instances, "local_runtime_remote_only", return_value=False):
            self.assertFalse(_instances._instance_running("demo"))


class SuspendNeedsAGatedFrontDoor(unittest.TestCase):
    def make(self, gated):
        from sandbox.activation import ActivationService
        from sandbox.activation.catalog import build_catalog
        from sandbox.activation.scheduler import ActivationScheduler
        from tests.test_activation_gateway import _records
        records, wp = _records()
        catalog = build_catalog(records, wp)
        calls = []
        scheduler = ActivationScheduler(
            catalog, ActivationService(), observe_state=lambda _route: "ready",
            activity_safe=lambda _route: (True, "idle"),
            suspend=lambda route, timeout: calls.append(route.route_id) or True,
            ingress_gated=lambda _route: gated)
        scheduler.reconcile()
        route = catalog.routes()[0]
        snapshot = scheduler.service.coordinator.snapshot(route.route_id)
        due = float(snapshot["last_activity"]) + int(snapshot["policy"]["idle_after_seconds"]) + 1
        return scheduler, route, calls, due

    def test_an_ungated_route_is_pinned_not_stopped(self):
        scheduler, route, calls, due = self.make(gated=False)
        results = scheduler.scan(now=due)
        self.assertEqual((results[0].action, results[0].reason), ("pinned", "ingress_not_gated"))
        self.assertEqual(calls, [])
        self.assertEqual(scheduler.service.coordinator.snapshot(route.route_id)["state"], "ready")

    def test_a_gated_route_is_suspended(self):
        scheduler, route, calls, due = self.make(gated=True)
        self.assertEqual(scheduler.scan(now=due)[0].action, "suspended")
        self.assertEqual(calls, [route.route_id])

    def test_the_caddyfile_check_reads_the_route_header(self):
        import tempfile
        from sandbox.commands.activation import caddyfile_gates_route
        with tempfile.TemporaryDirectory() as directory:
            caddyfile = Path(directory) / "Caddyfile"
            self.assertFalse(caddyfile_gates_route(caddyfile, "r-1"))
            caddyfile.write_text('handle {\n  header_up X-Sandbox-Route-ID "r-1"\n}\n')
            self.assertTrue(caddyfile_gates_route(caddyfile, "r-1"))
            self.assertFalse(caddyfile_gates_route(caddyfile, "r-2"))

    def test_a_failed_first_reconcile_does_not_end_the_scheduler(self):
        import io
        import threading
        from sandbox.activation import ActivationService
        from sandbox.activation.catalog import build_catalog
        from sandbox.activation.scheduler import ActivationScheduler
        from tests.test_activation_gateway import _records
        records, wp = _records()

        def broken(_route):
            raise RuntimeError("docker exploded")
        scheduler = ActivationScheduler(
            build_catalog(records, wp), ActivationService(), observe_state=broken,
            activity_safe=lambda _route: (True, "idle"), suspend=lambda *_: True)
        stop = threading.Event()
        stop.set()
        with mock.patch("sys.stderr", io.StringIO()) as errors:
            scheduler.run(interval_seconds=1, stop=stop, reconcile_first=True)
        self.assertIn("first reconcile failed (RuntimeError)", errors.getvalue())

    def test_the_served_gateway_reconciles_in_the_scheduler_thread(self):
        import threading
        from sandbox.activation import ActivationService
        from sandbox.activation.catalog import build_catalog
        from sandbox.activation.scheduler import ActivationScheduler
        from tests.test_activation_gateway import _records
        records, wp = _records()
        catalog = build_catalog(records, wp)
        observed = []
        scheduler = ActivationScheduler(
            catalog, ActivationService(), observe_state=lambda route: observed.append(route) or "ready",
            activity_safe=lambda _route: (True, "idle"), suspend=lambda *_: True)
        stop = threading.Event()
        stop.set()
        scheduler.run(interval_seconds=1, stop=stop, reconcile_first=True)
        self.assertEqual(len(observed), len(catalog.routes()))
        source = (ROOT / "sandbox" / "commands" / "activation.py").read_text(encoding="utf-8")
        serve_path = source[source.index('if args.action == "scan":'):]
        self.assertIn('"reconcile_first": True', serve_path)
        self.assertNotIn("scheduler.reconcile()", serve_path[serve_path.index("import threading"):])


class LegacyCoreNamesExist(unittest.TestCase):
    """Every `X = _core()` attribute a module reads must exist on sandbox_core."""

    def test_core_facade_attributes_exist(self):
        import sandbox_core

        def is_core_call(node):
            return (isinstance(node, ast.Call) and (
                getattr(node.func, "id", None) == "_core" or getattr(node.func, "attr", None) == "_core"))

        missing = []
        for path in sorted((ROOT / "sandbox").rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for function in ast.walk(tree):
                if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                names = {target.id for node in ast.walk(function) if isinstance(node, ast.Assign)
                         and is_core_call(node.value)
                         for target in node.targets if isinstance(target, ast.Name)}
                for node in ast.walk(function):
                    if not isinstance(node, ast.Attribute) or not isinstance(node.ctx, ast.Load):
                        continue
                    # `sc.name` after `sc = _core()`, or `_core().name` directly.
                    reads_core = ((isinstance(node.value, ast.Name) and node.value.id in names)
                                  or is_core_call(node.value))
                    if reads_core and not hasattr(sandbox_core, node.attr):
                        missing.append(f"{path.relative_to(ROOT)}:{node.lineno}:{node.attr}")
        self.assertEqual(missing, [])

if __name__ == "__main__":
    unittest.main()
