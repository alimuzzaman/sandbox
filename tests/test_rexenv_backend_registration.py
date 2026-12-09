"""The RexEnv backend is registered, honours wordpressRuntime, and never falls back.

docs/research/rexenv-runtime.md sections 3 and 5:
- the composition root registers the RexEnv backend with a registry-backed
  binding store and a site resolver;
- an existing instance keeps the runtime it was created with;
- a project that asks for a native runtime this machine has not opted into is
  refused, not given a Docker site.
"""

from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
import shutil
import stat
import sys
import tempfile
import unittest

from sandbox.application.runtime_service import RuntimeService
from sandbox.runtimes.base import (AdapterRegistry, OperationError, OperationRequest,
                                   OperationResult)
from sandbox.runtimes.registry import RuntimeBackendRegistry
from sandbox.runtimes.rexenv.adapter import RexEnvRefusal
from sandbox.runtimes.rexenv.composition import (RUNTIME_RECORD, RegistryBindingStore,
                                                 SiteResolver)
from tests.subprocess_support import run_test_process

ROOT = Path(__file__).resolve().parents[1]

# What the normalizer returns for a project that asks for RexEnv on a machine
# without an opt-in (sandbox/config/wordpress_runtime.py).
NOT_OPTED_IN = {"mode": "compose", "adapter": "compose", "source": "project_requirement",
                "explicit": False, "requestedMode": "owned_native",
                "reason": "explicit_selection_required",
                "projectRequirements": {"mode": "owned-native", "adapter": "rexenv"}}
PLAIN = {"mode": "compose", "adapter": "compose", "source": "default", "explicit": False,
         "reason": "selected", "projectRequirements": {}}


class _Adapter:
    kind = "wordpress"
    capabilities = frozenset({"ensure", "status", "destroy"})

    def __init__(self, name):
        self.name = name
        self.requests = []

    def invoke(self, request):
        self.requests.append(request)
        return OperationResult(True, request.operation, request.project_root, "wordpress",
                               {"adapter": self.name, "status": "ready"})


def _service(runtime, persisted):
    compose, rexenv = _Adapter("compose"), _Adapter("rexenv")
    adapters = AdapterRegistry()
    adapters.register("wordpress", compose, kinds=("wordpress",), owner="test")
    backends = RuntimeBackendRegistry()
    backends.register("compose", compose, project_kinds=("wordpress",), modes=("compose",),
                      owner="test")
    backends.register("rexenv", rexenv, project_kinds=("wordpress",),
                      modes=("owned_native",), owner="test")
    service = RuntimeService(
        resolve_descriptor=lambda root, label="default", **kw: {
            "kind": "wordpress", "wordpressRuntime": runtime},
        adapters=adapters, backends=backends,
        resolve_persisted=lambda root, label: persisted)
    return service, compose, rexenv


EXISTING_COMPOSE = {"mode": "compose", "adapter": "compose", "populated": True}
EXISTING_REXENV = {"mode": "owned_native", "adapter": "rexenv", "populated": True}


class SelectionHonoursOrRefuses(unittest.TestCase):
    def test_a_new_native_request_without_an_opt_in_is_refused_not_given_docker(self):
        service, compose, rexenv = _service(NOT_OPTED_IN, None)
        for operation in ("ensure", "status"):
            result = service.invoke(OperationRequest("/p", operation))
            self.assertIsInstance(result, OperationError, operation)
            self.assertEqual(result.code, "explicit_selection_required")
            self.assertIn("--runtime rexenv", result.suggestion)
        self.assertEqual((compose.requests, rexenv.requests), ([], []))
        self.assertEqual(service.check("/p", "ensure").code, "explicit_selection_required")

    def test_a_selection_without_an_instance_is_still_refused(self):
        service, compose, rexenv = _service(NOT_OPTED_IN, {"mode": "managed_native",
                                                           "adapter": "ubuntu-nspawn"})
        self.assertEqual(service.invoke(OperationRequest("/p", "ensure")).code,
                         "explicit_selection_required")
        self.assertEqual((compose.requests, rexenv.requests), ([], []))

    def test_an_existing_docker_site_is_not_blocked_by_that_request(self):
        service, compose, rexenv = _service(NOT_OPTED_IN, EXISTING_COMPOSE)
        result = service.invoke(OperationRequest("/p", "status"))
        self.assertEqual(result.data["adapter"], "compose")
        self.assertEqual(rexenv.requests, [])

    def test_an_existing_rexenv_instance_keeps_its_runtime(self):
        for runtime in (NOT_OPTED_IN, PLAIN):
            with self.subTest(source=runtime["source"]):
                service, compose, rexenv = _service(runtime, EXISTING_REXENV)
                result = service.invoke(OperationRequest("/p", "destroy"))
                self.assertIsInstance(result, OperationResult)
                self.assertEqual(result.data["adapter"], "rexenv")
                self.assertEqual(compose.requests, [])
                self.assertIsNone(service.check("/p", "status"))

    def test_an_explicit_other_runtime_for_an_existing_rexenv_instance_is_refused(self):
        explicit_compose = {**PLAIN, "projectRequirements": {"mode": "compose"}}
        service, compose, rexenv = _service(explicit_compose, EXISTING_REXENV)
        self.assertEqual(service.invoke(OperationRequest("/p", "ensure")).code,
                         "runtime_mode_change")
        service, compose, rexenv = _service(NOT_OPTED_IN, EXISTING_REXENV)
        result = service.invoke(OperationRequest("/p", "ensure",
                                                 arguments={"runtime": "docker"}))
        self.assertEqual(result.code, "runtime_mode_change")
        self.assertEqual((compose.requests, rexenv.requests), ([], []))

    def test_the_runtime_flag_creates_a_rexenv_instance(self):
        service, compose, rexenv = _service(NOT_OPTED_IN, None)
        result = service.invoke(OperationRequest("/p", "ensure",
                                                 arguments={"runtime": "rexenv"}))
        self.assertEqual(result.data["adapter"], "rexenv")
        self.assertEqual(compose.requests, [])


class _Registry:
    """The registry calls composition hands the store and resolver."""

    def __init__(self, records=None):
        self.records = dict(records or {})
        self.calls = []
        self.locked = 0

    def get(self, root, label="default"):
        return self.records.get((root, label))

    def find(self, instance):
        matches = [record for record in self.records.values()
                   if record.get("instance") == instance]
        return matches[0] if len(matches) == 1 else None

    def put(self, root, label="default", **fields):
        self.calls.append(("put", root, label, fields))
        record = {**self.records.get((root, label), {}), **fields,
                  "root": root, "label": label}
        self.records[(root, label)] = record
        return record

    def remove(self, root, label=None):
        self.calls.append(("remove", root, label))
        return self.records.pop((root, label), None) is not None

    @contextlib.contextmanager
    def lock(self):
        self.locked += 1
        yield


BOUND = {"native_name": "sb-demo.rex", "site_id": "7", "generation": 1,
         "canonical_url": "http://demo.localhost:28088", "php_version": "8.3",
         "server": "nginx", "pending_operation_id": None}


class RegistryBindingStoreTests(unittest.TestCase):
    def store(self, registry):
        return RegistryBindingStore(find_instance=registry.find, put=registry.put,
                                    remove=registry.remove)

    def test_a_pending_binding_marks_the_record_pending(self):
        registry = _Registry({("/p", "default"): {
            "instance": "demo", "root": "/p", "label": "default",
            "wordpress_runtime": dict(RUNTIME_RECORD)}})
        pending = {**BOUND, "site_id": None, "pending_operation_id": "op1"}
        self.store(registry).save("demo", pending)
        record = registry.records[("/p", "default")]
        self.assertEqual((record["status"], record["rexenv"]), ("pending", pending))
        self.assertNotIn("url", record)
        self.assertEqual(self.store(registry).load("demo"), pending)

    def test_a_settled_binding_makes_the_instance_ready_at_its_canonical_url(self):
        registry = _Registry({("/p", "default"): {
            "instance": "demo", "root": "/p", "label": "default",
            "wordpress_runtime": dict(RUNTIME_RECORD)}})
        self.store(registry).save("demo", BOUND)
        record = registry.records[("/p", "default")]
        self.assertEqual((record["status"], record["url"]),
                         ("ready", "http://demo.localhost:28088"))
        self.assertEqual(record["wordpress_runtime"], RUNTIME_RECORD)

    def test_clearing_the_binding_removes_the_record(self):
        registry = _Registry({("/p", "qa"): {
            "instance": "demo-qa", "root": "/p", "label": "qa",
            "wordpress_runtime": dict(RUNTIME_RECORD), "rexenv": BOUND}})
        self.store(registry).save("demo-qa", None)
        self.assertEqual(registry.records, {})
        self.assertIsNone(self.store(registry).load("demo-qa"))

    def test_it_never_writes_a_binding_into_a_docker_or_missing_record(self):
        registry = _Registry({("/p", "default"): {"instance": "demo", "root": "/p",
                                                  "label": "default"}})
        for name in ("demo", "absent"):
            with self.subTest(name=name), self.assertRaises(RexEnvRefusal):
                self.store(registry).save(name, BOUND)
        self.assertEqual(registry.calls, [])


class SiteResolverTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name).resolve()
        self.root = str(self.base / "demo")
        self.notices = []

    def resolver(self, registry, descriptor):
        return SiteResolver(
            load_descriptor=lambda root, label="default", **kw: {"root": self.root,
                                                                  **descriptor},
            registry_get=registry.get, put=registry.put,
            load_binding=lambda name: (registry.find(name) or {}).get("rexenv"),
            taken_names=lambda: {"demo"},
            derive_name=lambda root, taken, label="default": "demo-2"
            if "demo" in taken else "demo",
            wp_dir=lambda name: self.base / "runtime" / f"wp-{name}",
            name_lock=registry.lock, notice=self.notices.append)

    def test_ensure_reserves_a_rexenv_record_under_the_name_lock(self):
        registry = _Registry()
        site = self.resolver(registry, {"phpVersion": "8.2", "plugins_resolved": {
            "demo": {"source": {"kind": "path", "value": "."}, "active": True},
            "helper": {"source": {"kind": "path", "value": "/opt/helper"}, "active": False},
            "pro": {"source": {"kind": "path", "value": "/opt/pro"}, "active": False,
                    "on_demand": True}}})(OperationRequest(self.root, "ensure"))
        self.assertEqual(registry.locked, 1)
        self.assertEqual(registry.records[(self.root, "default")]["wordpress_runtime"],
                         RUNTIME_RECORD)
        self.assertEqual((site.instance, site.php_version, site.canonical_url),
                         ("demo-2", "8.2", "http://demo-2.localhost:28088"))
        self.assertEqual(site.wp_dir, str(self.base / "runtime" / "wp-demo-2"))
        self.assertEqual(dict(site.plugins), {"demo": self.root, "helper": "/opt/helper"})
        self.assertEqual(site.activate, ("demo",))

    def test_an_existing_record_keeps_its_name_and_canonical_url(self):
        exposed = {**BOUND, "canonical_url": "https://demo.example.test"}
        registry = _Registry({(self.root, "default"): {
            "instance": "demo", "root": self.root, "label": "default",
            "wordpress_runtime": dict(RUNTIME_RECORD), "rexenv": exposed}})
        site = self.resolver(registry, {})(OperationRequest(self.root, "apply"))
        self.assertEqual((site.instance, site.canonical_url, site.php_version),
                         ("demo", "https://demo.example.test", "8.3"))
        self.assertEqual((registry.calls, registry.locked), ([], 0))

    def test_refusals_happen_before_any_record_is_written(self):
        registry = _Registry()
        cases = {
            "unsupported_capability": {"plugins_resolved": {
                "woo": {"source": {"kind": "org", "value": None}, "active": True}}},
            "invalid_constant": {"constants": {"SECRET_LIST": ["x"]}},
        }
        for descriptor in ({"xdebug": True}, {"multisite": True}, {"server": "apache"}):
            with self.subTest(descriptor=descriptor), self.assertRaises(RexEnvRefusal) as caught:
                self.resolver(registry, descriptor)(OperationRequest(self.root, "ensure"))
            self.assertEqual(caught.exception.code, "unsupported_capability")
        for code, descriptor in cases.items():
            with self.subTest(code=code), self.assertRaises(RexEnvRefusal) as caught:
                self.resolver(registry, descriptor)(OperationRequest(self.root, "ensure"))
            self.assertEqual(caught.exception.code, code)
        with self.assertRaises(RexEnvRefusal) as caught:
            self.resolver(registry, {"phpVersion": "8.2.7"})(
                OperationRequest(self.root, "ensure"))
        self.assertEqual(caught.exception.capability, "wordpress.php")
        self.assertEqual(registry.calls, [])

    def test_an_inactive_org_plugin_is_named_as_not_installed(self):
        registry = _Registry()
        site = self.resolver(registry, {"plugins_resolved": {
            "query-monitor": {"source": {"kind": "org", "value": None}, "active": False}}})(
            OperationRequest(self.root, "ensure"))
        self.assertEqual(dict(site.plugins), {})
        self.assertEqual(len(self.notices), 1)
        self.assertIn("query-monitor", self.notices[0])

    def test_an_unsupported_feature_never_blocks_removing_an_instance(self):
        registry = _Registry({(self.root, "default"): {
            "instance": "demo", "root": self.root, "label": "default",
            "wordpress_runtime": dict(RUNTIME_RECORD), "rexenv": BOUND}})
        site = self.resolver(registry, {"xdebug": True})(OperationRequest(self.root, "destroy"))
        self.assertEqual(site.instance, "demo")

    def test_only_ensure_creates_and_a_docker_record_is_never_taken_over(self):
        registry = _Registry()
        with self.assertRaises(RexEnvRefusal) as caught:
            self.resolver(registry, {})(OperationRequest(self.root, "status"))
        self.assertEqual(caught.exception.code, "instance_missing")
        registry = _Registry({(self.root, "default"): {"instance": "demo", "root": self.root,
                                                       "label": "default"}})
        with self.assertRaises(RexEnvRefusal) as caught:
            self.resolver(registry, {})(OperationRequest(self.root, "ensure"))
        self.assertEqual(caught.exception.code, "runtime_mode_change")
        self.assertEqual(registry.calls, [])


class CompositionRootTests(unittest.TestCase):
    def test_the_runtime_service_resolves_a_wired_rexenv_backend(self):
        from sandbox.application.context import runtime_service
        from sandbox.runtimes.rexenv.adapter import RexEnvBackend

        spec = runtime_service({})._backends.resolve("wordpress", "owned_native", "rexenv")
        self.assertIsInstance(spec.adapter, RexEnvBackend)
        self.assertIsInstance(spec.adapter.resolve_site, SiteResolver)
        self.assertIsInstance(spec.adapter.store, RegistryBindingStore)
        # Registering does not qualify it: the live suite has not passed yet.
        self.assertEqual(spec.declaration["support_tier"], "implemented_unproven")
        self.assertFalse(spec.declaration["adoptable"])
        # `sb wp`, snapshot, restore and reset reach RexEnv through the dispatch
        # module; the CLI refuses the other wordpress.cli commands.
        self.assertTrue({"wordpress.cli", "wordpress.snapshot", "wordpress.restore",
                         "wordpress.reset", "exec"} <= spec.adapter.capabilities)


# Stands in for `sudo -n <helper> ...`: keeps a site list, logs every call.
FAKE_SUDO = r'''#!/usr/bin/env python3
import json, os, shutil, sys
args = sys.argv[1:]
with open(os.environ["FAKE_REX_LOG"], "a") as log:
    log.write(json.dumps(args) + "\n")
assert args[0] == "-n", args
if os.environ.get("FAKE_REX_REFUSE"):
    print("sudo: a password is required", file=sys.stderr)
    sys.exit(1)
verb, rest = args[2], args[3:]
path = os.environ["FAKE_REX_STATE"]
state = json.load(open(path)) if os.path.exists(path) else {"sites": [], "next": 1}
if verb == "rex":
    cmd = rest[rest.index("--") + 1:]
    reply = {}
    if cmd[:2] == ["site", "list"]:
        reply = state["sites"]
    elif cmd[:2] == ["site", "create"]:
        # Like rex without --path: it makes and manages the docroot.
        assert "--path" not in cmd, cmd
        docroot = os.path.join(os.environ["FAKE_REX_SITES"], cmd[2])
        os.makedirs(os.path.join(docroot, "wp-content", "plugins"))
        state["sites"].append({"id": state["next"], "name": cmd[2], "path": docroot,
                               "docrootManaged": True})
        state["next"] += 1
    elif cmd[:2] == ["site", "delete"]:
        if "--yes" not in cmd:
            sys.stderr.write("rex: aborted (nothing deleted)\n")
            sys.exit(1)
        for site in state["sites"]:
            if site["name"] == cmd[2]:
                shutil.rmtree(site["path"], ignore_errors=True)
        state["sites"] = [site for site in state["sites"] if site["name"] != cmd[2]]
    elif cmd[:2] == ["site", "info"]:
        reply = {"status": "running", "php": "8.3"}
    print(json.dumps(reply))
elif verb == "run":
    print("ok")
json.dump(state, open(path, "w"))
'''


class RexEnvThroughTheRealCli(unittest.TestCase):
    """`./sb ensure --runtime rexenv`, status and instance delete, with a fake helper."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(directory.cleanup)
        base = Path(directory.name).resolve()
        self.home = base / "home"
        (self.home / "runtime" / "bin").mkdir(parents=True)
        # Keeps compose-file regeneration from downloading wp-cli.
        (self.home / "runtime" / "bin" / "wp-cli.phar").write_text("phar")
        self.project = base / "projects" / "demo"
        self.project.mkdir(parents=True)
        self.bin = base / "bin"
        self.bin.mkdir()
        sudo = self.bin / "sudo"
        sudo.write_text(FAKE_SUDO)
        sudo.chmod(sudo.stat().st_mode | stat.S_IXUSR)
        self.log = base / "rex.log"
        self.state = base / "rex.json"
        self.rex_sites = base / "rex-sites"
        python = os.path.dirname(sys.executable)
        self.env = {
            "HOME": str(base), "SANDBOX_HOME": str(self.home),
            "SANDBOX_PROJECT_ROOTS": str(base / "projects"), "SANDBOX_AUTO_UPDATE": "0",
            "FAKE_REX_LOG": str(self.log), "FAKE_REX_STATE": str(self.state),
            "FAKE_REX_SITES": str(self.rex_sites),
            "DOCKER_HOST": "unix:///nonexistent/docker.sock", "NO_COLOR": "1",
            "PATH": f"{self.bin}:{python}:/usr/bin:/bin",
        }

    def configure(self, config):
        (self.project / "sandbox.config.json").write_text(json.dumps(config))

    def sb(self, *argv, cwd=None, **env):
        result = run_test_process([str(ROOT / "sb"), *argv], cwd=str(cwd or self.project),
                                  capture_output=True, text=True, check=False,
                                  env={**self.env, **env}, timeout=120)
        return result, result.stdout + result.stderr

    def records(self):
        path = self.home / "runtime" / "registry.json"
        return json.loads(path.read_text())["instances"] if path.exists() else {}

    def sites(self):
        return json.loads(self.state.read_text())["sites"] if self.state.exists() else []

    def test_a_native_request_without_the_flag_is_refused_and_nothing_is_created(self):
        self.configure({"plugins": {}, "wordpressRuntime": {"mode": "owned-native",
                                                            "adapter": "rexenv"}})
        result, output = self.sb("ensure", "--local", "--project-dir", str(self.project),
                                 "--json")
        self.assertEqual(result.returncode, 1, output)
        self.assertEqual(json.loads(result.stdout.strip().splitlines()[-1])["error"]["code"],
                         "explicit_selection_required")
        self.assertEqual(self.records(), {})
        self.assertFalse(self.log.exists(), output)

    def test_create_observe_and_delete_a_rexenv_instance(self):
        self.configure({"plugins": {"demo": "."}, "wordpressRuntime": {
            "mode": "owned-native", "adapter": "rexenv"}})
        result, output = self.sb("ensure", "--local", "--project-dir", str(self.project),
                                 "--runtime", "rexenv", "--json")
        self.assertEqual(result.returncode, 0, output)
        (record,) = self.records().values()
        self.assertEqual((record["instance"], record["status"], record["wordpress_runtime"]),
                         ("demo", "ready", RUNTIME_RECORD))
        self.assertEqual(record["rexenv"]["native_name"], "sb-demo.rex")
        self.assertEqual(record["url"], "http://demo.localhost:28088")
        self.assertEqual([site["name"] for site in self.sites()], ["sb-demo.rex"])
        # The docroot is the one RexEnv made; Sandbox makes none of its own.
        wp_dir = self.rex_sites / "sb-demo.rex"
        self.assertEqual(record["rexenv"]["docroot"], str(wp_dir))
        self.assertFalse((self.home / "runtime" / "wp-demo").exists())
        self.assertEqual(os.readlink(wp_dir / "wp-content" / "plugins" / "demo"),
                         str(self.project))
        self.assertNotIn("docker", self.log.read_text())

        # Later commands need no flag: the instance keeps its runtime.
        result, output = self.sb("ensure", "--local", "--project-dir", str(self.project),
                                 "--json")
        self.assertEqual(result.returncode, 0, output)
        self.assertEqual(len(self.sites()), 1)
        result, output = self.sb("status", "--project-dir", str(self.project), "--json")
        payload = json.loads(result.stdout.strip().splitlines()[-1])
        self.assertEqual((payload["instance"], payload["runtime"]["adapter"]),
                         ("demo", "rexenv"), output)
        self.assertIn(payload["state"], {"running", "unreachable"})

        result, output = self.sb("instance", "delete", "demo", "--dry-run", "--json")
        preview = json.loads(result.stdout.strip().splitlines()[-1])
        self.assertEqual((preview["would_remove"]["wp_dir"],
                          preview["would_remove"]["rexenv_site"]), (str(wp_dir), "sb-demo.rex"))
        result, output = self.sb("instance", "delete", "demo", "--yes")
        self.assertEqual(result.returncode, 0, output)
        self.assertEqual((self.records(), self.sites()), ({}, []))
        self.assertFalse(wp_dir.exists())

    def create(self, config=None):
        self.configure(config or {"plugins": {}, "wordpressRuntime": {
            "mode": "owned-native", "adapter": "rexenv"}})
        result, output = self.sb("ensure", "--local", "--project-dir", str(self.project),
                                 "--runtime", "rexenv", "--json")
        self.assertEqual(result.returncode, 0, output)

    def test_down_and_up_stop_and_start_the_rexenv_site(self):
        self.create()
        result, output = self.sb("down")
        self.assertEqual(result.returncode, 0, output)
        result, output = self.sb("up", "--json")
        self.assertEqual(result.returncode, 0, output)
        payload = json.loads(result.stdout.strip().splitlines()[-1])
        self.assertEqual((payload["ok"], payload["runtime"], payload["url"]),
                         (True, "rexenv", "http://demo.localhost:28088"))
        calls = [json.loads(line) for line in self.log.read_text().splitlines()]
        rex = [call[call.index("--") + 1:] for call in calls if "rex" in call and "--" in call]
        self.assertIn(["site", "stop", "sb-demo.rex"], rex)
        self.assertIn(["site", "start", "sb-demo.rex"], rex)
        self.assertNotIn("docker", self.log.read_text())

    def test_human_ensure_reports_the_rexenv_instance_and_succeeds(self):
        self.configure({"plugins": {}})
        result, output = self.sb("ensure", "--local", "--project-dir", str(self.project),
                                 "--runtime", "rexenv")
        self.assertEqual(result.returncode, 0, output)
        self.assertIn("ready at http://demo.localhost:28088", output)
        self.assertIn("RexEnv (sb-demo.rex)", output)

    def test_a_create_that_cannot_reach_rexenv_leaves_no_reservation(self):
        self.configure({"plugins": {}})
        result, output = self.sb("ensure", "--local", "--project-dir", str(self.project),
                                 "--runtime", "rexenv", "--json", FAKE_REX_REFUSE="1")
        self.assertEqual(result.returncode, 1, output)
        self.assertIn("rexenv_not_installed", output)
        # Nothing locks the project to RexEnv: no record, so --runtime docker
        # (or a later RexEnv create) starts clean.
        self.assertEqual(self.records(), {})

    def test_status_and_delete_act_on_the_record_whatever_the_project_now_says(self):
        self.create()
        self.configure({"plugins": {"plugin-check": True},
                        "wordpressRuntime": {"mode": "compose"}})
        result, output = self.sb("status", "--project-dir", str(self.project), "--json")
        payload = json.loads(result.stdout.strip().splitlines()[-1])
        self.assertTrue(payload["ok"], output)
        self.assertEqual(payload["runtime"]["adapter"], "rexenv")
        result, output = self.sb("instance", "delete", "demo", "--yes")
        self.assertEqual(result.returncode, 0, output)
        self.assertEqual((self.records(), self.sites()), ({}, []))

    def test_delete_works_after_the_project_directory_is_gone(self):
        self.create()
        snapshots = self.home / "runtime" / "snapshots" / "demo"
        snapshots.mkdir(parents=True)
        (snapshots / "old.sql").write_text("old")
        elsewhere = self.project.parent / "elsewhere"
        elsewhere.mkdir()
        shutil.rmtree(self.project)
        result, output = self.sb("instance", "delete", "demo", "--yes", cwd=elsewhere)
        self.assertEqual(result.returncode, 0, output)
        self.assertNotIn("Traceback", output)
        self.assertEqual((self.records(), self.sites()), ({}, []))
        # A later instance under the same name must not inherit these.
        self.assertFalse(snapshots.exists())

    def test_wp_reaches_rexenv_and_docker_only_commands_are_refused(self):
        self.create()
        result, output = self.sb("wp", "--project-dir", str(self.project), "option", "get",
                                 "home")
        self.assertEqual(result.returncode, 0, output)
        self.assertIn('"run"', self.log.read_text())
        before = self.log.read_text()
        result, output = self.sb("doctor")
        self.assertNotEqual(result.returncode, 0, output)
        self.assertIn("`sb doctor` is not supported on RexEnv instance 'demo'", output)
        self.assertEqual(self.log.read_text(), before)

    def test_init_does_not_build_a_docker_site_for_a_native_request(self):
        self.configure({"plugins": {}, "wordpressRuntime": {"mode": "owned-native",
                                                            "adapter": "rexenv"}})
        result, output = self.sb("init", "--project-dir", str(self.project))
        self.assertNotEqual(result.returncode, 0, output)
        self.assertIn("explicit choice", output)
        self.assertEqual(self.records(), {})

    def test_a_create_refused_before_any_site_leaves_nothing_to_clean_up(self):
        self.configure({"plugins": {}, "xdebug": True})
        result, output = self.sb("ensure", "--local", "--project-dir", str(self.project),
                                 "--runtime", "rexenv", "--json")
        self.assertEqual(result.returncode, 1, output)
        self.assertIn("unsupported_capability", output)
        self.assertEqual(self.records(), {})
        self.assertFalse(self.log.exists(), output)

    def test_delete_removes_a_record_reserved_by_a_create_that_got_no_binding(self):
        self.configure({"plugins": {}})
        root = str(self.project)
        record = {"instance": "demo", "root": root, "label": "default", "is_default": True,
                  "status": "pending", "wordpress_runtime": RUNTIME_RECORD}
        (self.home / "runtime" / "registry.json").write_text(json.dumps(
            {"version": 2, "instances": {f"{root}::default": record}}))
        result, output = self.sb("instance", "delete", "demo", "--yes")
        self.assertEqual(result.returncode, 0, output)
        self.assertEqual(self.records(), {})
        self.assertFalse(self.log.exists(), output)


class RexEnvUpFailure(unittest.TestCase):
    def test_up_json_reports_a_failed_start_as_one_document(self):
        import io
        from types import SimpleNamespace
        from unittest import mock
        from sandbox.commands import lifecycle
        backend = mock.Mock()
        backend.invoke.return_value = SimpleNamespace(ok=False, data={
            "state": "pending", "reason": {"code": "binding_pending", "message": "site is being created"}})
        out = io.StringIO()
        with mock.patch("sandbox.application.context.rexenv_backend", return_value=backend), \
                mock.patch("sandbox.project_registry.lifecycle.project_writer",
                           return_value=contextlib.nullcontext()), \
                contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as exited:
            lifecycle._rexenv_start_stop({"root": "/p"}, "demo", "start", json_output=True)
        self.assertEqual(exited.exception.code, 1)
        payload = json.loads(out.getvalue())
        self.assertEqual((payload["ok"], payload["runtime"], payload["error"]["code"]),
                         (False, "rexenv", "binding_pending"))


if __name__ == "__main__":
    unittest.main()
