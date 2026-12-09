"""Selecting Sandbox's RexEnv runtime (owned-native) without touching a host.

docs/research/rexenv-runtime.md section 3: a machine default chooses RexEnv for
new instances, an existing instance keeps the runtime it was created with, and
an explicit per-site Compose choice is the Docker fallback.
"""

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock


REXENV = {"mode": "owned-native", "adapter": "rexenv"}


def normalize(project=None, machine=None, default=None, persisted=None):
    from sandbox.config.wordpress_runtime import normalize_wordpress_runtime
    raw = {"project": project or {}, "machine_override": machine or {}}
    if default is not None:
        raw["machine_default"] = default
    if persisted is not None:
        raw["persisted"] = persisted
    return normalize_wordpress_runtime({"_wordpress_runtime_raw": raw})


class TestSelectionPrecedence(unittest.TestCase):
    def test_machine_default_selects_rexenv_for_a_new_instance(self):
        result = normalize(default=REXENV)
        self.assertEqual((result["mode"], result["adapter"], result["source"]),
                         ("owned_native", "rexenv", "machine_default"))
        self.assertTrue(result["explicit"])

    def test_existing_instance_keeps_its_runtime_under_a_new_default(self):
        result = normalize(default=REXENV,
                           persisted={"mode": "compose", "adapter": "compose"})
        self.assertEqual((result["mode"], result["adapter"], result["source"]),
                         ("compose", "compose", "persisted"))

    def test_project_compose_is_the_per_site_docker_fallback(self):
        result = normalize(project={"mode": "compose"}, default=REXENV)
        self.assertEqual((result["mode"], result["source"]),
                         ("compose", "project_requirement"))

    def test_gitignored_override_beats_the_machine_default(self):
        result = normalize(machine={"mode": "compose"}, default=REXENV)
        self.assertEqual((result["mode"], result["source"]),
                         ("compose", "machine_override"))

    def test_project_native_request_unlike_the_default_still_needs_an_opt_in(self):
        result = normalize(project={"mode": "managed-native", "adapter": "ubuntu-nspawn"},
                           default=REXENV)
        self.assertEqual((result["mode"], result["reason"]),
                         ("compose", "explicit_selection_required"))

    def test_project_settings_merge_over_the_default(self):
        result = normalize(project={"php": "8.3"}, default={**REXENV, "php": "8.2"})
        self.assertEqual((result["mode"], result["php"]), ("owned_native", "8.3"))

    def test_without_a_default_nothing_changes(self):
        result = normalize(persisted={"mode": "owned_native", "adapter": "rexenv"})
        self.assertEqual((result["mode"], result["source"]), ("compose", "default"))

    def test_invalid_default_and_persisted_values_fail(self):
        for kwargs in ({"default": {"mode": "owned-native"}},
                       {"default": {"mode": "rexenv"}},
                       {"default": REXENV, "persisted": {"mode": "docker"}}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                normalize(**kwargs)


class TestFacadeLayers(unittest.TestCase):
    def resolve(self, home, root, persisted):
        from sandbox.config.facade import resolve_project_config
        with mock.patch.dict(os.environ, {"SANDBOX_HOME": str(home)}):
            return resolve_project_config(
                root, legacy_loader=mock.Mock(return_value={}),
                persisted_runtime=persisted,
            )

    def test_machine_default_comes_from_sandbox_local_yml(self):
        with tempfile.TemporaryDirectory() as directory:
            home, root = Path(directory, "home"), Path(directory, "project")
            home.mkdir()
            root.mkdir()
            (root / "sandbox.config.json").write_text(json.dumps({}))
            (home / "sandbox.local.yml").write_text(
                "defaults:\n  wordpressRuntime:\n    mode: owned-native\n    adapter: rexenv\n")
            calls = []

            def persisted(project_root, label):
                calls.append((project_root, label))
                return None

            new = self.resolve(home, root, persisted)
            existing = self.resolve(home, root, lambda *_: {"mode": "compose"})
        self.assertEqual((new["wordpressRuntime"]["mode"], new["wordpressRuntime"]["source"]),
                         ("owned_native", "machine_default"))
        self.assertEqual(calls, [(str(root), "default")])
        self.assertEqual(existing["wordpressRuntime"]["mode"], "compose")
        self.assertEqual(existing["wordpressRuntime"]["source"], "persisted")

    def test_no_machine_file_means_compose_and_no_registry_lookup(self):
        with tempfile.TemporaryDirectory() as directory:
            home, root = Path(directory, "home"), Path(directory, "project")
            home.mkdir()
            root.mkdir()
            (root / "sandbox.config.json").write_text(json.dumps({}))
            persisted = mock.Mock(side_effect=AssertionError("not consulted"))
            result = self.resolve(home, root, persisted)
        self.assertEqual(result["wordpressRuntime"]["mode"], "compose")
        persisted.assert_not_called()

    def test_generic_compose_projects_ignore_the_machine_default(self):
        from sandbox.config import facade
        from sandbox.config.registry import SchemaRegistry
        provider = mock.Mock(spec=["resolve"])
        provider.resolve.return_value = {
            "_wordpress_runtime_raw": {"project": {}, "machine_override": {}}}
        schemas = SchemaRegistry()
        schemas.register("compose", provider, owner="test", order=20)
        persisted = mock.Mock(side_effect=AssertionError("not consulted"))
        with tempfile.TemporaryDirectory() as directory:
            home, root = Path(directory, "home"), Path(directory, "project")
            home.mkdir()
            root.mkdir()
            (root / "sandbox.config.json").write_text(json.dumps({"kind": "compose"}))
            (home / "sandbox.local.yml").write_text(
                "defaults:\n  wordpressRuntime:\n    mode: owned-native\n    adapter: rexenv\n")
            with mock.patch.dict(os.environ, {"SANDBOX_HOME": str(home)}), \
                    mock.patch.object(facade, "apply_common_config", side_effect=lambda r: r):
                result = facade.resolve_project_config(
                    root, legacy_loader=mock.Mock(return_value={}), schemas=schemas,
                    persisted_runtime=persisted)
        self.assertNotIn("machine_default", result["_wordpress_runtime_raw"])
        persisted.assert_not_called()

    def test_registry_entry_without_a_runtime_reads_as_compose(self):
        import sandbox_core
        with mock.patch.object(sandbox_core, "registry_get",
                               return_value={"instance": "demo"}):
            self.assertEqual(sandbox_core._persisted_wordpress_runtime("/p", "default"),
                             {"mode": "compose", "adapter": "compose"})
        with mock.patch.object(sandbox_core, "registry_get", return_value=None):
            self.assertIsNone(sandbox_core._persisted_wordpress_runtime("/p", "default"))
        with mock.patch.object(sandbox_core, "registry_get", return_value={
                "instance": "demo",
                "wordpress_runtime": {"mode": "owned_native", "adapter": "rexenv"}}):
            self.assertEqual(sandbox_core._persisted_wordpress_runtime("/p", "default"),
                             {"mode": "owned_native", "adapter": "rexenv"})


class TestRuntimeRefusals(unittest.TestCase):
    def test_selection_accepts_owned_native_as_a_dedicated_host_user(self):
        from sandbox.runtimes.base import RuntimeSelection
        selection = RuntimeSelection("/p", "default", "owned_native", "rexenv",
                                     "machine_default", isolation_level="dedicated_host_user")
        self.assertEqual(selection.mode, "owned_native")
        with self.assertRaises(ValueError):
            RuntimeSelection("/p", "default", "owned_native", "rexenv", "machine_default",
                             isolation_level="managed_container")

    def test_rexenv_is_adoptable_on_linux_with_its_evidence(self):
        from sandbox.runtimes.manifest import RUNTIME_DECLARATIONS
        declaration = next(item for item in RUNTIME_DECLARATIONS
                           if item["adapter_id"] == "rexenv")
        self.assertEqual(declaration["modes"], ("owned_native",))
        self.assertEqual(declaration["platforms"], ("linux",))
        self.assertTrue(declaration["adoptable"])
        self.assertTrue(declaration["evidence_id"])

    def test_unregistered_rexenv_backend_refuses_before_any_adapter(self):
        from sandbox.application.runtime_service import RuntimeService
        from sandbox.runtimes.base import AdapterRegistry, OperationError, OperationRequest
        from sandbox.runtimes.registry import RuntimeBackendRegistry
        compose = mock.Mock()
        compose.capabilities = frozenset({"ensure"})
        backends = RuntimeBackendRegistry()
        backends.register("compose", compose, project_kinds=("wordpress",),
                          modes=("compose",), owner="test")
        service = RuntimeService(
            resolve_descriptor=lambda *_a, **_k: {
                "kind": "wordpress",
                "wordpressRuntime": {"mode": "owned_native", "adapter": "rexenv",
                                     "explicit": True}},
            adapters=AdapterRegistry(), backends=backends,
            resolve_persisted=lambda *_a: None)
        error = service.check("/tmp/project", "ensure")
        self.assertIsInstance(error, OperationError)
        self.assertEqual(error.code, "unsupported_runtime")
        self.assertIn("compose", error.suggestion)
        result = service._runtime_selection_error(
            {"wordpressRuntime": {"mode": "owned_native", "adapter": "rexenv",
                                  "explicit": True}},
            OperationRequest("/tmp/project", "ensure"))
        self.assertEqual(result[1].code, "unsupported_runtime")
        compose.invoke.assert_not_called()

    def test_compose_refuses_a_rexenv_instance_before_docker(self):
        import sandbox.core._docker as docker
        entry = {"wordpress_runtime": {"mode": "owned_native", "adapter": "rexenv"}}
        with mock.patch.object(docker, "registry_find_instance", return_value=entry, create=True), \
                mock.patch.object(docker, "_require_local_docker_runtime") as engine, \
                mock.patch.object(docker.shutil, "which") as which:
            with self.assertRaises(SystemExit):
                docker.compose("ps", instance="demo")
        engine.assert_not_called()
        which.assert_not_called()

    def test_compose_guard_ignores_docker_and_unknown_instances(self):
        import sandbox.core._docker as docker
        for entry in (None, {"instance": "demo"},
                      {"wordpress_runtime": {"mode": "compose"}}):
            with self.subTest(entry=entry), \
                    mock.patch.object(docker, "registry_find_instance",
                                      return_value=entry, create=True):
                docker._refuse_owned_native_instance("demo")
        with mock.patch.object(docker, "registry_find_instance",
                               side_effect=OSError("unreadable"), create=True):
            docker._refuse_owned_native_instance("demo")


if __name__ == "__main__":
    unittest.main()
