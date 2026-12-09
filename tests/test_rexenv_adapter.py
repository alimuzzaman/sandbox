"""RexEnv backend lifecycle against a fake RexEnv client (no host effects).

docs/research/rexenv-runtime.md sections 1, 5 and 6: pending binding before
create, reconcile by exact native name, per-site start/stop, site-id-checked
delete, apply, and typed refusals with no Docker fallback.
"""

from pathlib import Path
import shutil
import tempfile
import unittest
import unittest.mock

from sandbox.runtimes.base import OperationRequest, OperationResult
from sandbox.runtimes.rexenv import adapter as rexenv_adapter
from sandbox.runtimes.rexenv.adapter import (RexEnvBackend, RexEnvRefusal, RexEnvSite,
                                             link_plugins, prepare_shared_dir,
                                             remove_wp_dir, write_mu_plugins)
from sandbox.runtimes.rexenv.binding import (BindingError, RexEnvBinding, canonical_url,
                                             native_name, pending_binding,
                                             reconcile_pending_binding)
from sandbox.runtimes.rexenv.client import RexError, RunResult, run_unit_name
from tests.subprocess_support import run_test_process

NATIVE = "sb-demo.rex"
URL = "http://demo.localhost:28088"


class FakeRex:
    """Records every call; site state follows create and delete."""

    def __init__(self, sites=(), *, db_name="wp_site"):
        self.sites = [dict(site) for site in sites]
        self.calls = []
        self.runs = []
        self.stops = []
        self.next_id = 41
        self.fail = {}
        self.keep_after_delete = False
        self.db_name = db_name

    def rex(self, *argv, timeout=120):
        self.calls.append(argv)
        failure = self.fail.get(argv[:2])
        if failure is not None:
            raise failure
        if argv[:2] == ("site", "list"):
            return {"sites": [dict(site) for site in self.sites]}
        if argv[:2] == ("site", "create"):
            self.next_id += 1
            self.sites.append({"id": self.next_id, "name": argv[2]})
            return {"id": self.next_id}
        if argv[:2] == ("site", "delete"):
            if "--yes" not in argv:
                raise RexError("rexenv_failed", "aborted (nothing deleted)")
            if not self.keep_after_delete:
                self.sites = [site for site in self.sites if site.get("name") != argv[2]]
            return {}
        if argv[:2] == ("site", "info"):
            return {"status": "running", "php": "8.2", "secret_path": "/x"}
        return {}

    def run(self, key, argv, *, cwd, timeout, env=None, paths=()):
        self.runs.append({"key": key, "argv": list(argv), "cwd": cwd, "timeout": timeout,
                          "env": dict(env or {}), "paths": tuple(paths)})
        stdout = self.db_name + "\n" if argv[-2:] == ["get", "DB_NAME"] else ""
        return RunResult(0, stdout, "", run_unit_name(key))

    def stop(self, unit):
        self.stops.append(unit)
        return True

    def rex_calls(self, *prefix):
        return [call for call in self.calls if call[:len(prefix)] == prefix]


class MemoryStore:
    def __init__(self, value=None):
        self.value = value
        self.history = []

    def load(self, instance):
        return self.value

    def save(self, instance, binding):
        self.value = None if binding is None else dict(binding)
        self.history.append(self.value)


class BackendCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.wp_dir = str(self.tmp / "instances" / "demo" / "wp")
        self.plugin_src = str(self.tmp / "src" / "my-plugin")
        Path(self.plugin_src).mkdir(parents=True)
        self.prepared = []
        self.ids = iter(f"op{n}" for n in range(100))

    def site(self, **overrides):
        values = {"instance": "demo", "wp_dir": self.wp_dir, "php_version": "8.2",
                  "canonical_url": URL, "plugins": {"my-plugin": self.plugin_src},
                  "constants": {"WP_DEBUG": True, "MY_KEY": "s3cret"}}
        values.update(overrides)
        return RexEnvSite(**values)

    def prepare(self, path):
        self.prepared.append(path)
        Path(path).mkdir(parents=True, exist_ok=True)

    def backend(self, client, store, *, probe=lambda url: 200, site=None):
        return RexEnvBackend(client, store=store, resolve_site=lambda request: site or self.site(),
                             prepare_dir=self.prepare, http_probe=probe,
                             operation_id=lambda: next(self.ids))

    def bound(self, site_id="42", **overrides):
        values = {"native_name": NATIVE, "canonical_url": URL, "php_version": "8.2",
                  "site_id": site_id}
        values.update(overrides)
        return RexEnvBinding(**values).to_dict()

    @staticmethod
    def request(operation, **arguments):
        return OperationRequest("/project", operation, "default", arguments)


class TestBindingHelpers(unittest.TestCase):
    def test_native_names_are_strict(self):
        self.assertEqual(native_name("demo-1"), "sb-demo-1.rex")
        for bad in ("Demo", "-x", "a/b", "a..b", "", "a" * 60, "x.rex", "demo_1"):
            with self.subTest(bad=bad), self.assertRaises(BindingError):
                native_name(bad)

    def test_canonical_url_for_unexposed_and_exposed_sites(self):
        self.assertEqual(canonical_url("demo"), URL)
        self.assertEqual(canonical_url("demo", "Demo.Example.com"), "https://demo.example.com")
        with self.assertRaises(BindingError):
            canonical_url("demo", "bad host")

    def test_binding_round_trips_and_refuses_unknown_keys(self):
        binding = RexEnvBinding.from_dict({"native_name": NATIVE, "canonical_url": URL,
                                           "php_version": "8.3", "site_id": 7})
        self.assertEqual(binding.site_id, "7")
        self.assertEqual(RexEnvBinding.from_dict(binding.to_dict()), binding)
        with self.assertRaises(BindingError):
            RexEnvBinding.from_dict({**binding.to_dict(), "path": "/srv/miu-data"})
        with self.assertRaises(BindingError):
            RexEnvBinding(native_name=NATIVE, canonical_url=URL, php_version="8.2")

    def test_reconcile_binds_by_exact_native_name_only(self):
        pending = pending_binding("demo", php_version="8.2", canonical=URL, operation_id="op")
        client = FakeRex([{"id": 9, "name": "sb-demo2.rex"}, {"id": 10, "name": "demo"},
                          {"id": 11, "domain": NATIVE}])
        result = reconcile_pending_binding(client, pending)
        self.assertEqual(result.site_id, "11")
        self.assertTrue(result.provisioning)

    def test_reconcile_leaves_an_absent_site_pending_and_refuses_duplicates(self):
        pending = pending_binding("demo", php_version="8.2", canonical=URL, operation_id="op")
        self.assertTrue(reconcile_pending_binding(FakeRex(), pending).pending)
        twice = FakeRex([{"id": 1, "name": NATIVE}, {"id": 2, "name": NATIVE}])
        with self.assertRaises(BindingError) as caught:
            reconcile_pending_binding(twice, pending)
        self.assertEqual(caught.exception.code, "site_ambiguous")

    def test_reconcile_does_not_list_for_a_bound_binding(self):
        client = FakeRex()
        binding = RexEnvBinding(native_name=NATIVE, canonical_url=URL, php_version="8.2",
                                site_id="3")
        self.assertIs(reconcile_pending_binding(client, binding), binding)
        self.assertEqual(client.calls, [])


class TestCreate(BackendCase):
    def test_create_writes_pending_binding_first_then_creates_and_finishes(self):
        client, store = FakeRex(), MemoryStore()
        result = self.backend(client, store).invoke(self.request("ensure"))
        self.assertIsInstance(result, OperationResult)
        self.assertTrue(result.ok, result.data)
        self.assertEqual((result.project_kind, result.data["state"], result.data["mutated"]),
                         ("wordpress", "created", True))
        first = store.history[0]
        self.assertIsNone(first["site_id"])
        self.assertEqual(first["pending_operation_id"], "op0")
        self.assertEqual(client.calls[0], ("site", "list"))
        self.assertEqual(client.rex_calls("site", "create"), [(
            "site", "create", NATIVE, "--type", "wordpress", "--php", "8.2",
            "--db", "mariadb", "--server", "nginx", "--path", self.wp_dir)])
        self.assertEqual(self.prepared, [self.wp_dir])
        self.assertEqual(client.rex_calls("site", "domains"),
                         [("site", "domains", NATIVE, "--add-alias", "demo.localhost")])
        self.assertEqual(store.value["site_id"], "42")
        self.assertIsNone(store.value["pending_operation_id"])
        self.assertEqual(store.value["canonical_url"], URL)

    def test_create_pins_canonical_url_and_constants_through_wp_cli_in_the_instance(self):
        client = FakeRex()
        self.backend(client, MemoryStore()).invoke(self.request("ensure"))
        argvs = [run["argv"] for run in client.runs]
        prefix = ["wp", f"--path={self.wp_dir}", "config", "set"]
        self.assertIn(prefix + ["WP_HOME", URL, "--type=constant"], argvs)
        self.assertIn(prefix + ["WP_SITEURL", URL, "--type=constant"], argvs)
        self.assertIn(prefix + ["WP_DEBUG", "true", "--raw", "--type=constant"], argvs)
        self.assertIn(prefix + ["MY_KEY", "s3cret", "--type=constant"], argvs)
        self.assertTrue(all(run["cwd"] == self.wp_dir for run in client.runs))
        self.assertEqual(len({run["key"] for run in client.runs}), len(client.runs))

    def test_create_links_plugins_at_depth_one_and_writes_rexenv_mu_plugins(self):
        self.backend(FakeRex(), MemoryStore()).invoke(self.request("ensure"))
        link = Path(self.wp_dir) / "wp-content" / "plugins" / "my-plugin"
        self.assertTrue(link.is_symlink())
        self.assertEqual(str(link.resolve()), str(Path(self.plugin_src).resolve()))
        mu = Path(self.wp_dir) / "wp-content" / "mu-plugins"
        loopback = (mu / "00-sandbox-loopback.php").read_text()
        mail = (mu / "00-sandbox-mail.php").read_text()
        self.assertIn("http://127.0.0.1:18088", loopback)
        self.assertIn("$args['headers']['Host'] = $host", loopback)
        self.assertIn("'127.0.0.1'", mail)
        self.assertIn("= 11025;", mail)
        self.assertNotIn("mailpit", mail)
        self.assertEqual((mu / "00-sandbox-mail.php").stat().st_mode & 0o777, 0o664)

    def test_activate_runs_wp_plugin_activate(self):
        client = FakeRex()
        self.backend(client, MemoryStore(), site=self.site(activate=("my-plugin",))).invoke(
            self.request("ensure"))
        self.assertIn(["wp", f"--path={self.wp_dir}", "plugin", "activate", "my-plugin"],
                      [run["argv"] for run in client.runs])

    def test_crash_after_create_is_reconciled_without_a_second_create(self):
        pending = pending_binding("demo", php_version="8.2", canonical=URL,
                                  operation_id="opX").to_dict()
        client = FakeRex([{"id": 77, "name": NATIVE}])
        store = MemoryStore(pending)
        result = self.backend(client, store).invoke(self.request("ensure"))
        self.assertTrue(result.ok, result.data)
        self.assertEqual(result.data["state"], "reconciled")
        self.assertEqual(client.rex_calls("site", "create"), [])
        self.assertEqual(store.value["site_id"], "77")
        self.assertIsNone(store.value["pending_operation_id"])

    def test_failed_create_keeps_the_pending_binding_for_the_next_ensure(self):
        client, store = FakeRex(), MemoryStore()
        client.fail[("site", "create")] = RexError("rexenv_not_running", "rex: not running",
                                                   returncode=2)
        result = self.backend(client, store).invoke(self.request("ensure"))
        self.assertFalse(result.ok)
        self.assertEqual((result.data["state"], result.data["reason"]["code"],
                          result.data["mutated"]), ("failed", "rexenv_not_running", True))
        self.assertIn("--runtime docker", result.data["suggestion"])
        self.assertIsNone(store.value["site_id"])
        self.assertEqual(store.value["pending_operation_id"], "op0")
        client.fail.clear()
        retry = self.backend(client, store).invoke(self.request("ensure"))
        self.assertTrue(retry.ok, retry.data)
        self.assertEqual(len(client.rex_calls("site", "create")), 2)
        self.assertEqual(store.value["site_id"], "42")

    def test_interrupted_provisioning_resumes_on_ensure(self):
        store = MemoryStore(self.bound("42", pending_operation_id="op9"))
        client = FakeRex([{"id": 42, "name": NATIVE}])
        result = self.backend(client, store).invoke(self.request("ensure"))
        self.assertTrue(result.ok, result.data)
        self.assertEqual(client.rex_calls("site", "create"), [])
        self.assertEqual(len(client.rex_calls("site", "domains")), 1)
        self.assertIsNone(store.value["pending_operation_id"])

    def test_ambiguous_sites_block_create(self):
        store = MemoryStore()
        client = FakeRex([{"id": 1, "name": NATIVE}, {"id": 2, "name": NATIVE}])
        result = self.backend(client, store).invoke(self.request("ensure"))
        self.assertFalse(result.ok)
        self.assertEqual(result.data["reason"]["code"], "site_ambiguous")
        self.assertEqual(client.rex_calls("site", "create"), [])

    def test_existing_alias_is_not_an_error(self):
        client = FakeRex()
        client.fail[("site", "domains")] = RexError("rexenv_failed", "rex: alias already exists")
        self.assertTrue(self.backend(client, MemoryStore()).invoke(self.request("ensure")).ok)

    def test_settled_binding_ensure_only_starts_the_site(self):
        client = FakeRex([{"id": 42, "name": NATIVE}])
        result = self.backend(client, MemoryStore(self.bound())).invoke(self.request("ensure"))
        self.assertTrue(result.ok, result.data)
        self.assertEqual(client.calls, [("site", "start", NATIVE)])
        with self.assertRaises(RexEnvRefusal):
            self.backend(client, MemoryStore(self.bound())).create(self.site())


    def test_fresh_create_refuses_a_leftover_docroot_and_drops_the_reservation(self):
        Path(self.wp_dir).mkdir(parents=True)
        Path(self.wp_dir, "wp-activate.php").write_text("<?php\n")
        client, store = FakeRex(), MemoryStore()
        result = self.backend(client, store).invoke(self.request("ensure"))
        self.assertFalse(result.ok)
        self.assertEqual((result.data["reason"]["code"], result.data["mutated"]),
                         ("wp_dir_conflict", False))
        self.assertIn("is not empty", result.data["reason"]["message"])
        self.assertEqual((client.calls, self.prepared, store.history), ([], [], [None]))
        self.assertTrue(Path(self.wp_dir, "wp-activate.php").exists())

    def test_prepare_failure_rolls_back_a_fresh_binding_with_a_stable_code(self):
        def refuse(path):
            raise PermissionError(1, "Operation not permitted", path)
        client, store = FakeRex(), MemoryStore()
        backend = RexEnvBackend(client, store=store, resolve_site=lambda request: self.site(),
                                prepare_dir=refuse, operation_id=lambda: next(self.ids))
        result = backend.invoke(self.request("ensure"))
        self.assertFalse(result.ok)
        self.assertEqual(result.data["reason"]["code"], "wp_dir_unwritable")
        self.assertEqual(client.rex_calls("site", "create"), [])
        self.assertIsNone(store.value)


class TestStartStop(BackendCase):
    def test_start_and_stop_name_only_this_site(self):
        for operation, verb in (("start", "start"), ("resume", "start"),
                                ("stop", "stop"), ("suspend", "stop")):
            client = FakeRex()
            with self.subTest(operation=operation):
                result = self.backend(client, MemoryStore(self.bound())).invoke(
                    self.request(operation))
                self.assertTrue(result.ok, result.data)
                self.assertEqual(client.calls, [("site", verb, NATIVE)])

    def test_never_an_instance_wide_stop(self):
        client = FakeRex()
        self.backend(client, MemoryStore(self.bound())).invoke(self.request("stop"))
        self.assertFalse([call for call in client.calls if call[0] in {"stop", "restart"}])
        self.assertFalse([call for call in client.calls if "--all" in call])

    def test_start_without_a_site_refuses(self):
        result = self.backend(FakeRex(), MemoryStore()).invoke(self.request("start"))
        self.assertFalse(result.ok)
        self.assertEqual((result.data["reason"]["code"], result.data["mutated"]),
                         ("instance_missing", False))

    def test_pending_binding_that_was_never_created_refuses_start(self):
        store = MemoryStore(pending_binding("demo", php_version="8.2", canonical=URL,
                                            operation_id="op").to_dict())
        client = FakeRex()
        result = self.backend(client, store).invoke(self.request("start"))
        self.assertEqual(result.data["reason"]["code"], "binding_pending")
        self.assertEqual(client.calls, [("site", "list")])


class TestDelete(BackendCase):
    def make_wp_dir(self):
        Path(self.wp_dir, "wp-content").mkdir(parents=True)
        Path(self.wp_dir, "wp-load.php").write_text("<?php\n")

    def test_delete_checks_site_id_relists_then_removes_wp_dir(self):
        self.make_wp_dir()
        client = FakeRex([{"id": 42, "name": NATIVE}, {"id": 5, "name": "sb-other.rex"}])
        store = MemoryStore(self.bound())
        result = self.backend(client, store).invoke(self.request("destroy"))
        self.assertTrue(result.ok, result.data)
        self.assertEqual(client.calls, [("site", "list"), ("site", "delete", NATIVE, "--yes"),
                                        ("site", "list")])
        self.assertFalse(Path(self.wp_dir).exists())
        self.assertIsNone(store.value)
        self.assertEqual(client.sites, [{"id": 5, "name": "sb-other.rex"}])

    def test_mismatched_site_id_refuses_and_keeps_everything(self):
        self.make_wp_dir()
        client = FakeRex([{"id": 43, "name": NATIVE}])
        store = MemoryStore(self.bound("42"))
        result = self.backend(client, store).invoke(self.request("destroy"))
        self.assertFalse(result.ok)
        self.assertEqual((result.data["reason"]["code"], result.data["mutated"]),
                         ("site_id_mismatch", False))
        self.assertEqual(client.rex_calls("site", "delete"), [])
        self.assertTrue(Path(self.wp_dir).exists())
        self.assertIsNotNone(store.value)

    def test_site_id_held_by_another_name_refuses(self):
        client = FakeRex([{"id": 42, "name": "sb-other.rex"}])
        result = self.backend(client, MemoryStore(self.bound("42"))).invoke(
            self.request("destroy"))
        self.assertEqual(result.data["reason"]["code"], "site_id_mismatch")
        self.assertEqual(client.rex_calls("site", "delete"), [])

    def test_ambiguous_names_refuse_delete(self):
        client = FakeRex([{"id": 42, "name": NATIVE}, {"id": 43, "domain": NATIVE}])
        result = self.backend(client, MemoryStore(self.bound("42"))).invoke(
            self.request("destroy"))
        self.assertEqual(result.data["reason"]["code"], "site_ambiguous")
        self.assertEqual(client.rex_calls("site", "delete"), [])

    def test_site_still_listed_after_delete_keeps_binding_and_files(self):
        self.make_wp_dir()
        client = FakeRex([{"id": 42, "name": NATIVE}])
        client.keep_after_delete = True
        store = MemoryStore(self.bound())
        result = self.backend(client, store).invoke(self.request("destroy"))
        self.assertFalse(result.ok)
        self.assertEqual((result.data["reason"]["code"], result.data["mutated"]),
                         ("site_delete_unconfirmed", True))
        self.assertTrue(Path(self.wp_dir).exists())
        self.assertIsNotNone(store.value)

    def test_pending_binding_never_created_just_clears_sandbox_state(self):
        self.make_wp_dir()
        store = MemoryStore(pending_binding("demo", php_version="8.2", canonical=URL,
                                            operation_id="op").to_dict())
        client = FakeRex()
        result = self.backend(client, store).invoke(self.request("destroy"))
        self.assertTrue(result.ok, result.data)
        self.assertEqual(client.rex_calls("site", "delete"), [])
        self.assertFalse(Path(self.wp_dir).exists())
        self.assertIsNone(store.value)

    def test_no_binding_touches_nothing(self):
        self.make_wp_dir()
        client = FakeRex()
        result = self.backend(client, MemoryStore()).invoke(self.request("destroy"))
        self.assertEqual((result.data["state"], result.data["mutated"]), ("absent", False))
        self.assertEqual(client.calls, [])
        self.assertTrue(Path(self.wp_dir).exists())

    def test_remove_wp_dir_refuses_shallow_and_symlinked_paths(self):
        with self.assertRaises(RexEnvRefusal):
            remove_wp_dir("/tmp")
        real = self.tmp / "a" / "real"
        real.mkdir(parents=True)
        link = self.tmp / "a" / "link"
        link.symlink_to(real)
        with self.assertRaises(RexEnvRefusal):
            remove_wp_dir(str(link))
        self.assertTrue(real.exists())


    def test_unremovable_docroot_keeps_the_binding_for_a_retry(self):
        def refuse(path):
            raise PermissionError(13, "Permission denied", "wp-activate.php")
        client, store = FakeRex([{"id": 42, "name": NATIVE}]), MemoryStore(self.bound())
        backend = RexEnvBackend(client, store=store, resolve_site=lambda request: self.site(),
                                remove_dir=refuse, operation_id=lambda: next(self.ids))
        result = backend.invoke(self.request("destroy"))
        self.assertFalse(result.ok)
        self.assertEqual(result.data["reason"]["code"], "wp_dir_remove_failed")
        self.assertEqual(store.value["site_id"], "42")
        retry = self.backend(client, store).invoke(self.request("destroy"))
        self.assertTrue(retry.ok, retry.data)
        self.assertEqual(client.rex_calls("site", "delete"), [("site", "delete", NATIVE, "--yes")])
        self.assertIsNone(store.value)


class TestApply(BackendCase):
    def test_php_pin_uses_rex_site_php_and_updates_the_binding(self):
        client, store = FakeRex(), MemoryStore(self.bound())
        result = self.backend(client, store, site=self.site(php_version="8.3")).invoke(
            self.request("apply"))
        self.assertTrue(result.ok, result.data)
        self.assertEqual(client.rex_calls("site", "php"), [("site", "php", NATIVE, "8.3")])
        self.assertEqual(store.value["php_version"], "8.3")
        self.assertEqual(result.data["changed"], ["php"])

    def test_constants_are_literal_wp_config_set(self):
        client = FakeRex()
        site = self.site(constants={"WP_MEMORY_LIMIT": "512M", "FLAG": False, "N": 3,
                                    "NOTHING": None})
        self.backend(client, MemoryStore(self.bound()), site=site).invoke(self.request("apply"))
        tails = [run["argv"][2:] for run in client.runs]
        self.assertIn(["config", "set", "WP_MEMORY_LIMIT", "512M", "--type=constant"], tails)
        self.assertIn(["config", "set", "FLAG", "false", "--raw", "--type=constant"], tails)
        self.assertIn(["config", "set", "N", "3", "--raw", "--type=constant"], tails)
        self.assertIn(["config", "set", "NOTHING", "null", "--raw", "--type=constant"], tails)
        self.assertEqual(client.rex_calls("site", "php"), [])

    def test_unrepresentable_constant_is_refused(self):
        result = self.backend(FakeRex(), MemoryStore(self.bound()),
                              site=self.site(constants={"LIST": [1]})).invoke(
            self.request("apply"))
        self.assertEqual(result.data["reason"]["code"], "invalid_constant")

    def test_web_tier_change_requires_recreate(self):
        client = FakeRex()
        result = self.backend(client, MemoryStore(self.bound()),
                              site=self.site(server="apache")).invoke(self.request("apply"))
        self.assertFalse(result.ok)
        self.assertEqual((result.data["state"], result.data["reason"]["code"],
                          result.data["mutated"]), ("blocked", "recreate_required", False))
        self.assertEqual(client.calls, [])
        self.assertEqual(client.runs, [])

    def test_unsupported_features_refuse_with_docker_alternative_and_no_effect(self):
        cases = ({"xdebug": True}, {"multisite": True}, {"object_cache": "memcached"})
        for overrides in cases:
            for operation, store_value in (("apply", self.bound()), ("ensure", None)):
                client, store = FakeRex(), MemoryStore(store_value)
                with self.subTest(overrides=overrides, operation=operation):
                    result = self.backend(client, store, site=self.site(**overrides)).invoke(
                        self.request(operation))
                    self.assertFalse(result.ok)
                    self.assertEqual((result.data["state"], result.data["reason"]["code"]),
                                     ("unsupported", "unsupported_capability"))
                    self.assertIn("--runtime docker", result.data["suggestion"])
                    self.assertFalse(result.data["mutated"])
                    self.assertEqual(client.runs, [])
                    self.assertFalse([c for c in client.calls if c[:2] != ("site", "list")])
                    self.assertEqual(store.value, store_value)

    def test_exposing_later_repins_and_rewrites_urls(self):
        client, store = FakeRex(), MemoryStore(self.bound())
        exposed = "https://demo.example.com"
        result = self.backend(client, store, site=self.site(canonical_url=exposed)).invoke(
            self.request("apply"))
        self.assertTrue(result.ok, result.data)
        self.assertEqual(client.rex_calls("site", "domains"),
                         [("site", "domains", NATIVE, "--add-alias", "demo.example.com")])
        tails = [run["argv"][2:] for run in client.runs]
        self.assertIn(["config", "set", "WP_HOME", exposed, "--type=constant"], tails)
        self.assertIn(["search-replace", URL, exposed, "--skip-columns=guid"], tails)
        self.assertEqual(store.value["canonical_url"], exposed)


class TestStatusAndInvoke(BackendCase):
    def test_status_reads_site_info_and_probes_the_canonical_url(self):
        probed = []
        client = FakeRex()
        result = self.backend(client, MemoryStore(self.bound()),
                              probe=lambda url: probed.append(url) or 302).invoke(
            self.request("status"))
        self.assertTrue(result.ok, result.data)
        self.assertEqual(client.calls, [("site", "info", NATIVE)])
        self.assertEqual(probed, [URL])
        self.assertEqual((result.data["state"], result.data["http_status"]), ("running", 302))
        self.assertEqual(result.data["site"], {"status": "running", "php": "8.2"})
        self.assertEqual(result.data["runtime"]["mode"], "owned_native")

    def test_status_reports_unreachable_and_absent(self):
        result = self.backend(FakeRex(), MemoryStore(self.bound()),
                              probe=lambda url: None).invoke(self.request("status"))
        self.assertEqual((result.data["state"], result.data["running"]), ("unreachable", False))
        absent = self.backend(FakeRex(), MemoryStore()).invoke(self.request("status"))
        self.assertEqual(absent.data["state"], "absent")

    def test_outage_refuses_without_docker_fallback(self):
        client = FakeRex()
        client.fail[("site", "start")] = RexError("rexenv_not_running", "rex: not running",
                                                  returncode=2)
        result = self.backend(client, MemoryStore(self.bound())).invoke(self.request("start"))
        self.assertFalse(result.ok)
        self.assertEqual((result.data["state"], result.data["reason"]["code"]),
                         ("failed", "rexenv_not_running"))
        self.assertNotIn("compose", str(result.data["runtime"]))

    def test_exec_runs_in_the_instance_with_its_key(self):
        client = FakeRex()
        result = self.backend(client, MemoryStore(self.bound())).invoke(
            self.request("exec", argv=["php", "-v"], timeout=30, key="job-1"))
        self.assertTrue(result.ok, result.data)
        self.assertEqual(client.runs[0]["argv"], ["php", "-v"])
        self.assertEqual((client.runs[0]["key"], client.runs[0]["cwd"],
                          client.runs[0]["timeout"]), ("job-1", self.wp_dir, 30))
        self.assertEqual(result.data["unit"], run_unit_name("job-1"))

    def test_unknown_operation_and_missing_resolver_are_typed(self):
        result = self.backend(FakeRex(), MemoryStore()).invoke(self.request("open"))
        self.assertEqual(result.data["reason"]["code"], "unsupported_capability")
        bare = RexEnvBackend(FakeRex(), store=MemoryStore())
        self.assertEqual(bare.invoke(self.request("status")).data["reason"]["code"],
                         "rexenv_unconfigured")


class TestFilesAndRegistration(BackendCase):

    def test_wp_dir_conflict_names_why_a_docroot_cannot_be_adopted(self):
        target = self.tmp / "docroot"
        self.assertIsNone(rexenv_adapter.wp_dir_conflict(str(target)))
        target.mkdir()
        self.assertIsNone(rexenv_adapter.wp_dir_conflict(str(target)))
        with unittest.mock.patch.object(rexenv_adapter.os, "getuid", return_value=-7):
            self.assertIn("belongs to uid", rexenv_adapter.wp_dir_conflict(str(target)))
        (target / "index.php").write_text("<?php\n")
        self.assertEqual(rexenv_adapter.wp_dir_conflict(str(target)), "is not empty")
        self.assertEqual(rexenv_adapter.wp_dir_conflict(str(target / "index.php")),
                         "is not a directory")

    def test_link_plugins_refuses_a_real_directory_and_replaces_a_stale_link(self):
        plugins = Path(self.wp_dir) / "wp-content" / "plugins"
        (plugins / "my-plugin").mkdir(parents=True)
        with self.assertRaises(RexEnvRefusal):
            link_plugins(self.wp_dir, {"my-plugin": self.plugin_src})
        (plugins / "my-plugin").rmdir()
        (plugins / "my-plugin").symlink_to(self.tmp)
        self.assertEqual(link_plugins(self.wp_dir, {"my-plugin": self.plugin_src}),
                         ("my-plugin",))
        self.assertEqual(str((plugins / "my-plugin").readlink()), self.plugin_src)

    def test_site_spec_rejects_unsafe_slugs_and_constant_names(self):
        for overrides in ({"plugins": {"../x": "/a"}}, {"plugins": {"x": "rel"}},
                          {"constants": {"bad name": 1}}, {"wp_dir": "relative"},
                          {"instance": "Bad"}):
            with self.subTest(overrides=overrides), self.assertRaises(BindingError):
                self.site(**overrides)

    def test_prepare_shared_dir_only_creates_the_directory_off_linux(self):
        target = self.tmp / "x" / "wp"
        self.assertEqual(prepare_shared_dir(str(target), platform="darwin"),
                         {"shared": False, "reason": "not_linux"})
        self.assertTrue(target.is_dir())

    def test_registry_resolves_rexenv_for_owned_native_and_manifest_stays_unproven(self):
        from sandbox.runtimes.manifest import RUNTIME_DECLARATIONS
        from sandbox.runtimes.registry import RuntimeBackendRegistry, register_rexenv_backend
        backends = RuntimeBackendRegistry()
        backend = RexEnvBackend(FakeRex(), store=MemoryStore())
        register_rexenv_backend(backends, backend)
        spec = backends.resolve("wordpress", "owned_native", "rexenv")
        self.assertIs(spec.adapter, backend)
        self.assertIsNone(backends.resolve("wordpress", "compose", "rexenv"))
        declaration = next(item for item in RUNTIME_DECLARATIONS
                           if item["adapter_id"] == "rexenv")
        self.assertEqual((declaration["support_tier"], declaration["adoptable"],
                          declaration["evidence_id"]), ("implemented_unproven", False, None))
        self.assertIs(spec.declaration, declaration)

    def test_mu_plugins_are_valid_php(self):
        php = shutil.which("php")
        if php is None:
            self.skipTest("php is not installed")
        write_mu_plugins(self.wp_dir)
        mu = Path(self.wp_dir) / "wp-content" / "mu-plugins"
        for name in (rexenv_adapter.LOOPBACK_MU_PLUGIN, rexenv_adapter.MAIL_MU_PLUGIN):
            result = run_test_process([php, "-l", str(mu / name)], capture_output=True,
                                      text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
