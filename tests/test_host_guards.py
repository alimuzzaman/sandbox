"""Host settings for another tenant's paths and readiness command."""
from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from unittest import mock

from sandbox.config import host_guards
from sandbox.config.host_guards import (
    HostGuardConfigError, machine_forbidden_roots, machine_guard_check,
)
from sandbox.hosting.baselines import BaselineError
from sandbox.hosting.baselines.models import DRIVER, Capability
from sandbox.hosting.native.models import NativeHostingError, validate_wp_dir

WP_DIR = "/home/sb/sandbox/runtime/hosts/demo/dev/wp"
GUARD = ("/usr/local/bin/tenant-site", "guard-status", "--json")


def host(config):
    return mock.patch.object(host_guards, "_host_config", return_value=config)


def capability_doc(guard_check):
    return {"version": 1, "driver": DRIVER, "wordpress": {"service": "web", "volume": "wordpress"},
            "database": {"service": "db", "volume": "database"}, "writers": ["web"],
            "guard_check": guard_check if isinstance(guard_check, str) else list(guard_check)}


class ProviderTests(unittest.TestCase):
    def test_unset_forbids_no_root_and_allows_no_guard(self):
        for config in (None, {}, {"hosting": {}}, {"hosting": {"native": {}, "site_baseline": {}}},
                       {"hosting": {"native": {"forbidden_roots": None}}}):
            with self.subTest(config=config):
                self.assertEqual(machine_forbidden_roots(config), ())
                self.assertIsNone(machine_guard_check(config))

    def test_set_values_are_used(self):
        config = {"hosting": {"native": {"forbidden_roots": ["/srv/tenant-a", "/etc/tenant-a"]},
                              "site_baseline": {"guard_check": ["/usr/local/bin/site-guard", "status"]}}}
        self.assertEqual(machine_forbidden_roots(config), ("/srv/tenant-a", "/etc/tenant-a"))
        self.assertEqual(machine_guard_check(config), ("/usr/local/bin/site-guard", "status"))

    def test_empty_roots_list_means_none(self):
        self.assertEqual(machine_forbidden_roots({"hosting": {"native": {"forbidden_roots": []}}}), ())

    def test_invalid_values_refuse(self):
        for roots in ("/srv/x", ["/"], ["srv/x"], ["/srv/../etc"], ["/srv/x/"], ["/srv/x y"], [1]):
            with self.subTest(roots=roots), self.assertRaises(HostGuardConfigError):
                machine_forbidden_roots({"hosting": {"native": {"forbidden_roots": roots}}})
        for argv in ([], "/bin/x", ["guard"], ["/bin/x", "a;b"], ["/bin/x", "$(id)"], ["/bin/x", ""]):
            with self.subTest(argv=argv), self.assertRaises(HostGuardConfigError):
                machine_guard_check({"hosting": {"site_baseline": {"guard_check": argv}}})
        for config in ({"hosting": []}, {"hosting": {"native": "x"}}):
            with self.subTest(config=config), self.assertRaises(HostGuardConfigError):
                machine_forbidden_roots(config)

    def test_missing_local_file_sets_nothing(self):
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch("sandbox.core._paths.CONFIG_LOCAL", Path(directory) / "sandbox.local.yml"):
            self.assertEqual(host_guards.host_forbidden_roots(), ())
            self.assertIsNone(host_guards.host_guard_check())

    def test_local_file_is_read_and_a_corrupt_one_refuses(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sandbox.local.yml"
            with mock.patch("sandbox.core._paths.CONFIG_LOCAL", path):
                path.write_text("hosting:\n  native:\n    forbidden_roots: [/srv/tenant-b]\n")
                self.assertEqual(host_guards.host_forbidden_roots(), ("/srv/tenant-b",))
                path.write_text("hosting:\n  native:\n    forbidden_roots: [/srv/tenant-b]\nother: [\n")
                with self.assertRaises(HostGuardConfigError):
                    host_guards.host_forbidden_roots()
                with self.assertRaises(NativeHostingError):
                    validate_wp_dir("/srv/tenant-b/sites/x")
                path.write_text("- a list\n")
                with self.assertRaises(HostGuardConfigError):
                    host_guards.host_guard_check()


class NativeWpDirTests(unittest.TestCase):
    def test_unset_roots_refuse_nothing(self):
        with host(None):
            for path in (WP_DIR, "/srv/tenant-data/sites/x"):
                with self.subTest(path=path):
                    self.assertEqual(validate_wp_dir(path), path)

    def test_configured_roots_are_refused(self):
        with host({"hosting": {"native": {"forbidden_roots": ["/srv/tenant-data", "/etc/tenant-env"]}}}):
            for path in ("/srv/tenant-data/sites/x", "/etc/tenant-env/disposable/x", "/srv/tenant-data"):
                with self.subTest(path=path), self.assertRaises(NativeHostingError):
                    validate_wp_dir(path)
            self.assertEqual(validate_wp_dir(WP_DIR), WP_DIR)
            self.assertEqual(validate_wp_dir("/srv/tenant-data2/sites/x"), "/srv/tenant-data2/sites/x")

    def test_invalid_setting_refuses_every_path(self):
        with host({"hosting": {"native": {"forbidden_roots": ["/"]}}}):
            with self.assertRaises(NativeHostingError) as caught:
                validate_wp_dir(WP_DIR)
        self.assertIn("forbidden_roots", str(caught.exception))


class BaselineGuardTests(unittest.TestCase):
    def test_capability_checks_shape_only(self):
        argv = ("/usr/local/bin/site-guard", "status")
        self.assertEqual(Capability.parse(capability_doc(argv)).guard_check, argv)
        self.assertEqual(Capability.parse(capability_doc(GUARD)).guard_check, GUARD)
        for bad in ([], ["guard"], ["/bin/x", "a;b"], ["/bin/x", "$(id)"], ["/bin/../x"], ["/"], ["/bin/x/"], "/bin/x"):
            with self.subTest(bad=bad), self.assertRaises(BaselineError):
                Capability.parse(capability_doc(bad))

    def test_apply_validation_compares_with_the_host_setting(self):
        from sandbox.core._hosting import HostingRefusal, require_host_guard_check
        argv = ("/usr/local/bin/site-guard", "status")
        with host({"hosting": {"site_baseline": {"guard_check": list(argv)}}}):
            require_host_guard_check(argv)
            with self.assertRaises(HostingRefusal) as refused:
                require_host_guard_check(GUARD)
        self.assertEqual(refused.exception.code, "site_baseline_invalid")
        with host({"hosting": {"site_baseline": {"guard_check": ["guard"]}}}):
            with self.assertRaises(HostingRefusal):
                require_host_guard_check(GUARD)

    def test_a_host_without_a_guard_setting_creates_no_baseline(self):
        from sandbox.core._hosting import HostingRefusal, require_host_guard_check
        from sandbox.hosting.baselines import targets
        for config in (None, {"hosting": {"site_baseline": {}}}):
            with self.subTest(config=config), host(config):
                with self.assertRaises(HostingRefusal) as refused:
                    require_host_guard_check(GUARD, creating=True)
                self.assertEqual(refused.exception.code, "site_baseline_invalid")
                self.assertIn("sets no hosting.site_baseline.guard_check", str(refused.exception))
                with self.assertRaises(BaselineError):
                    targets.target_from_apply(None, {"site_baseline": capability_doc(GUARD)},
                                              {}, incarnation="", copy_id="", request_id="", job_id="",
                                              source_revision="", manifest_digest="")

    def test_revalidating_an_existing_manifest_needs_no_guard_setting(self):
        from sandbox.core._hosting import HostingRefusal, require_host_guard_check
        with host(None):
            require_host_guard_check(GUARD)
        # A set key is still compared on every validation.
        with host({"hosting": {"site_baseline": {"guard_check": ["/usr/local/bin/other", "status"]}}}):
            with self.assertRaises(HostingRefusal):
                require_host_guard_check(GUARD)


class CopyParityTests(unittest.TestCase):
    """models.py keeps its own copies so the worker bundle imports nothing new."""

    def test_argument_rule_matches(self):
        from sandbox.hosting.baselines import models
        self.assertEqual(models._GUARD_ARG.pattern, host_guards._ARG.pattern)

    def test_new_target_checks_the_host_command(self):
        from sandbox.hosting.baselines import targets
        argv = ("/usr/local/bin/site-guard", "status")
        with host({"hosting": {"site_baseline": {"guard_check": list(argv)}}}):
            with self.assertRaises(BaselineError):
                targets.target_from_apply(None, {"site_baseline": capability_doc(GUARD)},
                                          {}, incarnation="", copy_id="", request_id="", job_id="",
                                          source_revision="", manifest_digest="")

    def test_dangling_local_file_link_refuses(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sandbox.local.yml"
            path.symlink_to(Path(directory) / "gone.yml")
            with mock.patch("sandbox.core._paths.CONFIG_LOCAL", path), self.assertRaises(HostGuardConfigError):
                host_guards.host_forbidden_roots()


class ManifestTests(unittest.TestCase):
    def test_settings_are_registered_and_inert(self):
        from sandbox.config.manifest import MACHINE_CONFIG_PROVIDERS, apply_machine_config
        owners = {item[0]: item[2] for item in MACHINE_CONFIG_PROVIDERS}
        self.assertEqual(owners["hosting.native.forbidden_roots"], "sandbox.config.host_guards")
        self.assertEqual(owners["hosting.site_baseline.guard_check"], "sandbox.config.host_guards")
        self.assertNotIn("hosting", apply_machine_config({}))
        resolved = apply_machine_config({"hosting": {"native": {"forbidden_roots": ["/srv/a", "/srv/a"]},
                                                     "site_baseline": {"guard_check": "bad"}}})
        self.assertEqual(resolved["hosting"]["native"]["forbidden_roots"], ["/srv/a"])
        self.assertEqual(resolved["hosting"]["site_baseline"]["guard_check"], "bad")


if __name__ == "__main__":
    unittest.main()
