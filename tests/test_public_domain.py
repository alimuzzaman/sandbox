"""hosting.public_base_domain: the machine's domain for public remote hostnames."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from sandbox.config.public_domain import (
    PublicDomainConfigError, configured_public_base_domain, machine_public_base_domain,
    normalize_base_domain,
)


class PublicBaseDomainTests(unittest.TestCase):
    def _with_local(self, text):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "sandbox.local.yml"
        if text is not None:
            path.write_text(text)
        patcher = mock.patch("sandbox.core._paths.CONFIG_LOCAL", path)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_value_is_normalized(self):
        self.assertEqual(normalize_base_domain(" Sandbox.Example.Com. "), "sandbox.example.com")
        for bad in ("", "localhost", "-a.example.com", "a..example.com", "a b.com", None, 3):
            with self.subTest(bad=bad), self.assertRaises(PublicDomainConfigError):
                normalize_base_domain(bad)

    def test_unset_returns_none_and_configured_refuses_with_the_key(self):
        self.assertIsNone(machine_public_base_domain({}))
        self.assertIsNone(machine_public_base_domain({"hosting": {"native": {}}}))
        self._with_local(None)
        with self.assertRaises(PublicDomainConfigError) as caught:
            configured_public_base_domain()
        self.assertIn("hosting.public_base_domain", str(caught.exception))
        self.assertEqual(caught.exception.code, "public_base_domain_unconfigured")

    def test_configured_value_is_read_from_the_local_file(self):
        self._with_local("hosting:\n  public_base_domain: Sandbox.Example.Com\n")
        self.assertEqual(configured_public_base_domain(), "sandbox.example.com")

    def test_invalid_or_unreadable_config_refuses(self):
        self._with_local("hosting:\n  public_base_domain: not a domain\n")
        with self.assertRaises(PublicDomainConfigError):
            configured_public_base_domain()
        self._with_local("hosting: [\n")
        with self.assertRaises(PublicDomainConfigError):
            configured_public_base_domain()

    def test_deploy_reports_a_stable_error_code(self):
        from sandbox.commands.deploy import _deploy_error_code
        self.assertEqual(_deploy_error_code(PublicDomainConfigError("x"), None),
                         "public_base_domain_unconfigured")

    def test_setting_is_registered_and_inert(self):
        from sandbox.config.manifest import MACHINE_CONFIG_PROVIDERS, apply_machine_config
        owners = {item[0]: item[2] for item in MACHINE_CONFIG_PROVIDERS}
        self.assertEqual(owners["hosting.public_base_domain"], "sandbox.config.public_domain")
        self.assertNotIn("hosting", apply_machine_config({}))
        resolved = apply_machine_config({"hosting": {"public_base_domain": "Sandbox.Example.Com"}})
        self.assertEqual(resolved["hosting"]["public_base_domain"], "sandbox.example.com")
        bad = apply_machine_config({"hosting": {"public_base_domain": "not a domain"}})
        self.assertEqual(bad["hosting"]["public_base_domain"], "not a domain")


if __name__ == "__main__":
    unittest.main()
