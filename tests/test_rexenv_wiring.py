"""Tests for RexEnv Slice 3/4/5 operation-boundary, CLI, and remote wiring."""

from __future__ import annotations

import argparse
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from sandbox.application.runtime_service import RuntimeService
from sandbox.core import _docker, _remote
from sandbox.hosting import front_door
from sandbox.runtimes.base import AdapterRegistry, OperationError, OperationRequest, OperationResult
from sandbox.runtimes.registry import RuntimeBackendRegistry
from sandbox.runtimes.rexenv import dispatch as rex_dispatch
from sandbox.runtimes.rexenv.client import RunResult
from tests.subprocess_support import run_test_process


_NO_REXENV = mock.patch("sandbox.runtimes.rexenv.client._installed_config", return_value=None)


def setUpModule():
    # Independent of any RexEnv installed on the machine running the tests.
    _NO_REXENV.start()


def tearDownModule():
    _NO_REXENV.stop()


class _FakeAdapter:
    kind = "wordpress"
    capabilities = frozenset({"ensure", "status"})

    def __init__(self, label="fake"):
        self.label = label
        self.requests = []

    def invoke(self, request: OperationRequest) -> OperationResult:
        self.requests.append(request)
        return OperationResult(
            ok=True,
            operation=request.operation,
            project_kind="wordpress",
            project_root=request.project_root,
            data={"adapter": self.label, "status": "ready"},
        )


class RexEnvCliAndServiceWiringTests(unittest.TestCase):
    def test_ensure_parser_accepts_runtime_and_owned_native_creation_mode(self):
        repo = Path(__file__).resolve().parent.parent
        res = run_test_process(
            [str(repo / "sb"), "ensure", "--help"],
            cwd=str(repo),
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("--runtime {docker,rexenv}", res.stdout)
        self.assertIn("owned-native", res.stdout)

    def test_runtime_flag_override_selects_backend_and_guards_populated_instance(self):
        rex_adapter = _FakeAdapter("rexenv")
        compose_adapter = _FakeAdapter("compose")
        adapters = AdapterRegistry()
        adapters.register("wordpress", compose_adapter, kinds=("wordpress",), owner="test")
        backends = RuntimeBackendRegistry()
        backends.register("compose", compose_adapter, project_kinds=("wordpress",), modes=("compose",), owner="test")
        backends.register("rexenv", rex_adapter, project_kinds=("wordpress",), modes=("owned_native",), owner="test")

        descriptor = {
            "kind": "wordpress",
            "wordpressRuntime": {"mode": "owned_native", "adapter": "rexenv", "explicit": True},
        }
        service = RuntimeService(
            resolve_descriptor=lambda root, label="default", **kw: descriptor,
            adapters=adapters,
            backends=backends,
            resolve_persisted=lambda root, label: None,
        )
        # Explicit --runtime docker overrides a machine owned_native default for a new site.
        res_docker = service.invoke(
            OperationRequest("/tmp/proj", "ensure", arguments={"runtime": "docker"})
        )
        self.assertIsInstance(res_docker, OperationResult)
        self.assertEqual(res_docker.data["adapter"], "compose")

        # Explicit --runtime rexenv routes to rexenv backend.
        res_rex = service.invoke(
            OperationRequest("/tmp/proj", "ensure", arguments={"runtime": "rexenv"})
        )
        self.assertIsInstance(res_rex, OperationResult)
        self.assertEqual(res_rex.data["adapter"], "rexenv")

        # Conflicting --runtime on a populated instance is refused with runtime_mode_change.
        populated_service = RuntimeService(
            resolve_descriptor=lambda root, label="default", **kw: descriptor,
            adapters=adapters,
            backends=backends,
            resolve_persisted=lambda root, label: {
                "populated": True, "mode": "compose", "adapter": "compose",
            },
        )
        err = populated_service.invoke(
            OperationRequest("/tmp/proj", "ensure", arguments={"runtime": "rexenv"})
        )
        self.assertIsInstance(err, OperationError)
        self.assertEqual(err.code, "runtime_mode_change")

    def test_wpcli_dispatches_owned_native_without_docker_compose(self):
        fake_res = mock.MagicMock(returncode=0, stdout="6.8.0\n", stderr="", rexenv=True)
        with mock.patch.object(_docker, "_managed_execution_gate", return_value=None), \
             mock.patch.object(rex_dispatch, "is_rexenv_instance", return_value=True), \
             mock.patch.object(rex_dispatch, "run_rexenv_wpcli", return_value=fake_res) as run_rex, \
             mock.patch.object(_docker, "compose") as compose_mock:
            out = _docker._wpcli_unleased(["core", "version"], "demo", capture=True, timeout=60)
        self.assertIs(out, fake_res)
        run_rex.assert_called_once_with("demo", ["core", "version"], check=True, capture=True, timeout=60)
        compose_mock.assert_not_called()

    def test_run_rexenv_wpcli_executes_inside_namespace_client(self):
        fake_client = mock.MagicMock()
        fake_client.run.return_value = RunResult(0, "ok\n", "", "sandbox-rexenv-run-wpcli-demo")
        binding = {
            "native_name": "sb-demo.rex",
            "site_id": "site-7",
            "canonical_url": "http://demo.localhost:28088",
            "php_version": "8.3",
            "server": "nginx",
        }
        res = rex_dispatch.run_rexenv_wpcli(
            "demo",
            ["core", "version"],
            capture=True,
            timeout=45,
            client=fake_client,
            binding=binding,
            wp_dir_path=Path("/tmp/wp-demo"),
        )
        self.assertEqual(res.returncode, 0)
        self.assertEqual(res.stdout, "ok\n")
        fake_client.run.assert_called_once()
        argv = fake_client.run.call_args.args[1]
        self.assertEqual(argv, ["wp", "--path=/tmp/wp-demo", "core", "version"])

    def test_wp_dir_is_the_docroot_recorded_in_the_binding(self):
        docroot = "/var/lib/sandbox-rexenv/rexenv/Sites/sb-demo.rex"
        entry = {"rexenv": {"native_name": "sb-demo.rex", "docroot": docroot}}
        with mock.patch.object(rex_dispatch, "_registry_entry_for_instance", return_value=entry):
            self.assertEqual(rex_dispatch._wp_dir_for_instance("demo"), Path(docroot))
        entry = {"rexenv": {"native_name": "sb-demo.rex"}}
        with mock.patch.object(rex_dispatch, "_registry_entry_for_instance", return_value=entry), \
                self.assertRaises(rex_dispatch.rex_data.DataError) as caught:
            rex_dispatch._wp_dir_for_instance("demo")
        self.assertEqual(caught.exception.code, "rexenv_docroot_missing")

    def test_cmd_snapshot_restore_reset_and_logs_dispatch_rexenv_without_compose(self):
        from sandbox.commands import data as cmd_data
        from sandbox.commands import lifecycle as cmd_lifecycle

        with tempfile.TemporaryDirectory() as td:
            snap_root = Path(td)
            (snap_root / "snap1").mkdir()
            (snap_root / "@install").mkdir()
            (snap_root / "@install" / "db.sql").write_text("SELECT 1;")
            args_snap = argparse.Namespace(resolved_instance="demo", name="s1", force=False, db_only=True)
            with mock.patch.object(cmd_data, "preflight_instance_capability", return_value=None), \
                 mock.patch.object(cmd_data, "_is_herd_instance", return_value=False), \
                 mock.patch.object(cmd_data, "snapshots_dir", return_value=snap_root), \
                 mock.patch.object(rex_dispatch, "is_rexenv_instance", return_value=True), \
                 mock.patch.object(rex_dispatch, "rexenv_snapshot", return_value={"ok": True}) as snap_fn, \
                 mock.patch.object(cmd_data, "_capture_snapshot") as docker_cap:
                cmd_data.cmd_snapshot({}, args_snap)
            snap_fn.assert_called_once_with("demo", snap_root, "s1", db_only=True)
            docker_cap.assert_not_called()

            args_restore = argparse.Namespace(resolved_instance="demo", name="snap1", yes=True)
            with mock.patch.object(cmd_data, "preflight_instance_capability", return_value=None), \
                 mock.patch.object(cmd_data, "_is_herd_instance", return_value=False), \
                 mock.patch.object(cmd_data, "snapshots_dir", return_value=snap_root), \
                 mock.patch.object(cmd_data, "_confirm_destructive_action", return_value=True), \
                 mock.patch.object(rex_dispatch, "is_rexenv_instance", return_value=True), \
                 mock.patch.object(rex_dispatch, "rexenv_restore", return_value={"ok": True}) as res_fn, \
                 mock.patch.object(cmd_data, "_restore_snapshot") as docker_res:
                cmd_data.cmd_restore({}, args_restore)
            res_fn.assert_called_once_with("demo", snap_root, "snap1")
            docker_res.assert_not_called()

            args_logs = argparse.Namespace(resolved_instance="demo", lines=50, since=None, follow=False)
            with mock.patch.object(cmd_lifecycle, "_remote_lifecycle", return_value=None), \
                 mock.patch.object(cmd_lifecycle._core(), "registry_find_instance", return_value=None), \
                 mock.patch.object(cmd_lifecycle, "_is_herd_instance", return_value=False), \
                 mock.patch.object(rex_dispatch, "is_rexenv_instance", return_value=True), \
                 mock.patch.object(rex_dispatch, "rexenv_read_logs", return_value={"content": "line1\n"}) as logs_fn, \
                 mock.patch.object(cmd_lifecycle, "compose") as docker_compose:
                cmd_lifecycle.cmd_logs({}, args_logs)
            logs_fn.assert_called_once_with("demo", source="nginx", lines=50)
            docker_compose.assert_not_called()


class RexEnvRemoteAdmissionAndNginxRouteTests(unittest.TestCase):
    def test_zero_subnets_skips_docker_network_ssh_probe(self):
        with mock.patch.object(_remote, "ssh_run") as ssh_mock:
            decision = _remote.remote_network_capacity_admission(
                {"ssh": "u@h"}, required_subnets=0,
            )
        self.assertTrue(decision["ok"])
        self.assertEqual(decision["status"], "skipped")
        self.assertEqual(decision["required_subnets"], 0)
        ssh_mock.assert_not_called()

    def test_nginx_instance_routes_dispatch_with_incarnation_and_refuse_without(self):
        entry = {"front_door": "nginx", "ssh": "u@h"}
        inc = "inc_" + "b2" * 16
        with mock.patch.object(_remote, "ssh_run") as ssh_mock:
            with self.assertRaises(front_door.FrontDoorError) as ctx:
                _remote.configure_instance_https_route(entry, "a.example.test", 28088)
            self.assertEqual(ctx.exception.code, "front_door_incarnation_required")
            with self.assertRaises(front_door.FrontDoorError):
                _remote.remove_instance_https_route(entry, "a.example.test")
            with self.assertRaises(front_door.FrontDoorError):
                _remote.instance_route_hosts(entry, 28088)
        ssh_mock.assert_not_called()

        from sandbox.hosting.front_door import nginx as nginx_fd
        with mock.patch.object(nginx_fd, "configure_instance_route") as cfg_mock:
            _remote.configure_instance_https_route(
                entry, "a.example.test", 28088, incarnation=inc, instance_name="demo",
            )
        cfg_mock.assert_called_once_with(
            entry, incarnation_id=inc, instance_name="demo", hostnames=["a.example.test"], port=28088,
        )

        with mock.patch.object(nginx_fd, "list_instance_routes", return_value={
            "routes": [{"incarnation_id": inc, "hostnames": ["a.example.test"], "port": 28088}]
        }):
            _remote.verify_instance_https_route(entry, "a.example.test", 28088, incarnation=inc)
            self.assertEqual(
                _remote.instance_route_hosts(entry, 28088, incarnation=inc),
                ["a.example.test"],
            )

        with mock.patch.object(nginx_fd, "remove_instance_route") as rm_mock:
            _remote.remove_instance_https_route(entry, "a.example.test", incarnation=inc)
        rm_mock.assert_called_once_with(entry, inc)


if __name__ == "__main__":
    unittest.main()
