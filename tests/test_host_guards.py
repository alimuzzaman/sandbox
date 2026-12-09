"""Host settings for another tenant's paths and readiness command."""
from __future__ import annotations

import unittest
from unittest import mock

from sandbox.config import host_guards
from sandbox.config.host_guards import (
    DEFAULT_FORBIDDEN_ROOTS, DEFAULT_GUARD_CHECK, HostGuardConfigError,
    machine_forbidden_roots, machine_guard_check,
)
from sandbox.hosting.baselines import BaselineError
from sandbox.hosting.baselines.models import DRIVER, Capability
from sandbox.hosting.native.models import NativeHostingError, validate_wp_dir

WP_DIR = "/home/sb/sandbox/runtime/hosts/demo/dev/wp"


def host(config):
    return mock.patch.object(host_guards, "_host_config", return_value=config)


def capability_doc(guard_check):
    return {"version": 1, "driver": DRIVER, "wordpress": {"service": "web", "volume": "wordpress"},
            "database": {"service": "db", "volume": "database"}, "writers": ["web"],
            "guard_check": list(guard_check)}


class ProviderTests(unittest.TestCase):
    def test_unset_gives_fallback(self):
        for config in (None, {}, {"hosting": {}}, {"hosting": {"native": {}, "site_baseline": {}}},
                       {"hosting": {"native": {"forbidden_roots": None}}}):
            with self.subTest(config=config):
                self.assertEqual(machine_forbidden_roots(config), DEFAULT_FORBIDDEN_ROOTS)
                self.assertEqual(machine_guard_check(config), DEFAULT_GUARD_CHECK)

    def test_set_values_replace_fallback(self):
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

    def test_unreadable_host_config_gives_fallback(self):
        with mock.patch("sandbox.core._config.load_config", side_effect=SystemExit(1)):
            self.assertEqual(host_guards.host_forbidden_roots(), DEFAULT_FORBIDDEN_ROOTS)
            self.assertEqual(host_guards.host_guard_check(), DEFAULT_GUARD_CHECK)


class NativeWpDirTests(unittest.TestCase):
    def test_fallback_roots_still_refused(self):
        with host(None):
            for path in ("/srv/miu-data/sites/x", "/etc/xs-rexenv/disposable/x"):
                with self.subTest(path=path), self.assertRaises(NativeHostingError):
                    validate_wp_dir(path)
            self.assertEqual(validate_wp_dir(WP_DIR), WP_DIR)

    def test_configured_roots_replace_fallback(self):
        with host({"hosting": {"native": {"forbidden_roots": ["/home/sb/sandbox/runtime"]}}}):
            with self.assertRaises(NativeHostingError):
                validate_wp_dir(WP_DIR)
            self.assertEqual(validate_wp_dir("/srv/miu-data/sites/x"), "/srv/miu-data/sites/x")

    def test_invalid_setting_refuses_every_path(self):
        with host({"hosting": {"native": {"forbidden_roots": ["/"]}}}):
            with self.assertRaises(NativeHostingError) as caught:
                validate_wp_dir(WP_DIR)
        self.assertIn("forbidden_roots", str(caught.exception))


class BaselineGuardTests(unittest.TestCase):
    def test_fallback_command_accepted(self):
        with host(None):
            cap = Capability.parse(capability_doc(DEFAULT_GUARD_CHECK))
        self.assertEqual(cap.guard_check, DEFAULT_GUARD_CHECK)

    def test_configured_command_replaces_fallback(self):
        argv = ("/usr/local/bin/site-guard", "status", "--json")
        with host({"hosting": {"site_baseline": {"guard_check": list(argv)}}}):
            self.assertEqual(Capability.parse(capability_doc(argv)).guard_check, argv)
            self.assertEqual(Capability(1, DRIVER, "web", "wordpress", "db", "database", ("web",)).guard_check,
                             argv)
            with self.assertRaises(BaselineError):
                Capability.parse(capability_doc(DEFAULT_GUARD_CHECK))

    def test_invalid_setting_refuses(self):
        with host({"hosting": {"site_baseline": {"guard_check": ["guard"]}}}):
            with self.assertRaises(BaselineError):
                Capability.parse(capability_doc(DEFAULT_GUARD_CHECK))


if __name__ == "__main__":
    unittest.main()
