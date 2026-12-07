"""`sb test unit` on an unregistered checkout, and `--workspace` on remote tests.

Feedback 3bf0061f: a pure unit run aborted because ensure could not activate
an unbuilt plugin, and a single `--workspace` was dropped before target
resolution.
"""
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import sandbox.commands.debug as debug


PLUGIN_FAILURE = ("managed plugin activate failed; unresolved declared plugin(s): "
                  "xspeed; retry after repairing the configured plugin state")


class _Stop(Exception):
    pass


def _args(mode, **overrides):
    values = dict(project_dir="/fixture", label=None, instance=None, mode=mode,
                  provision_only=False, local=True, remote=None, workspace=None,
                  timeout=60, output_profile="smart", json=False, passthrough=[])
    values.update(overrides)
    return SimpleNamespace(**values)


class _Registry:
    """An unregistered root; `ensure` registers it as a side effect."""

    ConfigError = ValueError

    def __init__(self, suite="unit", entries=None):
        self.suite = suite
        self.entries = list(entries or [])

    def load_project_config(self, _path, label=None, config_file=None):
        return {"root": "/fixture", "tests": {"suite": self.suite}}

    def registry_list_for_root(self, _root):
        return list(self.entries)

    def registry_get(self, _root, label=None):
        wanted = label or "default"
        return next((e for e in self.entries if e["label"] == wanted), None)


def _ensure_service(registry, error=None):
    calls = []

    def invoke(request):
        calls.append(request)
        registry.entries.append({"instance": "fixture", "label": "default",
                                 "status": "pending"})
        if error is not None:
            raise error
        return SimpleNamespace(data={"instance": "fixture"})

    return SimpleNamespace(invoke=invoke), calls


def _local_target():
    return {"target_service": SimpleNamespace(
        resolve=lambda _request: SimpleNamespace(kind="local"))}


class UnitTestOnUnregisteredCheckout(unittest.TestCase):
    def _run(self, registry, args, service):
        runs = []
        with patch.object(debug, "_core", return_value=registry), \
                patch("sandbox.application.context.durable_job_dependencies",
                      return_value=_local_target()), \
                patch("sandbox.application.context.wordpress_runtime_service",
                      return_value=service), \
                patch("sandbox.application.context.managed_native_instance_selected",
                      return_value=None), \
                patch.object(debug, "_ensure_test_runner_tools",
                             return_value={"phpunit": "phpunit", "composer": "composer"}), \
                patch.object(debug, "_provision_test_harness") as harness, \
                patch.object(debug, "_run_tests") as integration, \
                patch.object(debug, "_run_tests_unit",
                             side_effect=lambda inst, *_rest, **_kw: runs.append(inst) or 0):
            debug.cmd_test({}, args)
        return runs, harness, integration

    def test_unit_runs_past_plugin_activation_failure(self):
        registry = _Registry()
        service, calls = _ensure_service(registry, ValueError(PLUGIN_FAILURE))
        runs, harness, integration = self._run(registry, _args("unit"), service)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0].operation, "ensure")
        self.assertEqual(calls[0].label, "default")
        self.assertFalse(calls[0].arguments["create"])
        self.assertEqual(runs, ["fixture"])
        harness.assert_not_called()
        integration.assert_not_called()

    def test_unit_runs_after_clean_provisioning(self):
        registry = _Registry()
        service, calls = _ensure_service(registry)
        runs, _harness, _integration = self._run(registry, _args("unit"), service)
        self.assertEqual(len(calls), 1)
        self.assertEqual(runs, ["fixture"])

    def test_unit_stops_on_any_other_ensure_failure(self):
        registry = _Registry()
        service, _calls = _ensure_service(
            registry, ValueError("instance_route_unavailable: no answer"))
        with self.assertRaises(SystemExit):
            self._run(registry, _args("unit"), service)

    def test_unit_does_not_provision_when_root_already_has_instances(self):
        registry = _Registry(entries=[{"instance": "fixture-qa", "label": "qa"}])
        service, calls = _ensure_service(registry)
        with self.assertRaises(SystemExit):
            self._run(registry, _args("unit"), service)
        self.assertEqual(calls, [])

    def test_integration_still_requires_a_provisioned_instance(self):
        registry = _Registry(suite="integration")
        service, calls = _ensure_service(registry, ValueError(PLUGIN_FAILURE))
        with self.assertRaises(SystemExit):
            self._run(registry, _args("integration"), service)
        self.assertEqual(calls, [])

    def test_plugin_failure_is_fatal_when_label_layer_selects_integration(self):
        registry = _Registry()
        service, _calls = _ensure_service(registry, ValueError(PLUGIN_FAILURE))
        original = registry.load_project_config

        def layered(path, label=None, config_file=None):
            conf = original(path, label=label, config_file=config_file)
            if label == "default":
                conf["tests"] = {"suite": "integration"}
            return conf

        registry.load_project_config = layered
        with self.assertRaises(SystemExit):
            self._run(registry, _args(None), service)


class RemoteTestWorkspaceSelection(unittest.TestCase):
    def _requests(self, workspace):
        requests = []

        def resolve(request):
            requests.append(request)
            raise _Stop()

        args = _args("unit", local=False, remote="xspeed-dev", workspace=workspace)
        with patch.object(debug, "_core", return_value=_Registry()), \
                patch("sandbox.application.context.durable_job_dependencies",
                      return_value={"target_service": SimpleNamespace(resolve=resolve)}):
            with self.assertRaises(_Stop):
                debug.cmd_test({}, args)
        return requests

    def test_single_workspace_reaches_target_request(self):
        requests = self._requests(["ws-37a8"])
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0].workspace, "ws-37a8")
        self.assertEqual(requests[0].remote, "xspeed-dev")

    def test_no_workspace_leaves_project_default(self):
        self.assertIsNone(self._requests(None)[0].workspace)

    def test_repeated_workspaces_keep_fan_out_target_unpinned(self):
        self.assertIsNone(self._requests(["a", "b"])[0].workspace)


class RemoteTransportUnitEnsureSkip(unittest.TestCase):
    def test_local_unit_test_command_detection(self):
        from sandbox.transports.remote_jobs import _is_local_unit_test_command

        self.assertTrue(_is_local_unit_test_command(
            ["sb", "test", "--local", "--project-dir", ".", "unit"]
        ))
        self.assertTrue(_is_local_unit_test_command(
            ["sb", "test", "--local", "--project-dir", ".", "--config-file", "sandbox.config.json",
             "unit", "--", "--filter", "OptionLockTest"]
        ))
        self.assertFalse(_is_local_unit_test_command(
            ["sb", "test", "--local", "--project-dir", ".", "integration"]
        ))
        self.assertFalse(_is_local_unit_test_command(
            ["sb", "test", "--project-dir", ".", "unit"]
        ))
        self.assertFalse(_is_local_unit_test_command(
            ["sb", "e2e", "--local", "--project-dir", "."]
        ))


if __name__ == "__main__":
    unittest.main()
