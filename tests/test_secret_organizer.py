from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from sandbox.secrets.audit import SecretAudit
from sandbox.secrets.models import SecretBrokerError
from sandbox.secrets.organizer import (
    GROUPS, SecretGroup, SecretOrganizerConfigError, classify, configured_groups, machine_groups,
    machine_zshrc_migrate, organize,
)
from sandbox.secrets.parser import SecretParseError, parse_document
from sandbox.secrets.service import SecretService
from sandbox.secrets.sources import SourceRegistry


FIXTURE = (
    "export CLOUDFLARE_API_TOKEN='cf-token'\n"
    "export ANTHROPIC_API_KEY='dev-key'\n"
    "# keeps its own note\n"
    "export WP_ORG_SVN_PASS='svn-pass'\n"
    "export OPENAI_API_KEY='prod-key'\n"
    "export SOME_UNKNOWN_THING='unknown'\n"
)


_NO_LOCAL_CONFIG = tempfile.TemporaryDirectory()


def setUpModule():
    # organize() reads this machine's sandbox.local.yml; keep the developer's own out.
    patcher = mock.patch("sandbox.core._paths.CONFIG_LOCAL",
                         Path(_NO_LOCAL_CONFIG.name) / "sandbox.local.yml")
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)
    unittest.addModuleCleanup(_NO_LOCAL_CONFIG.cleanup)


def _organize(text: str):
    return organize(parse_document(text.encode("utf-8")))


class TestOrganizer(unittest.TestCase):
    def test_groups_keys_by_owner_and_keeps_unknown_keys(self):
        report = _organize(FIXTURE)
        titles = [title for title, _ in report.groups]
        self.assertEqual(titles, [
            "Cloudflare and tunnels", "Code and package publishing",
            "Third-party service credentials", "Ungrouped",
        ])
        self.assertEqual(dict(report.groups)["Ungrouped"], ["SOME_UNKNOWN_THING"])
        self.assertEqual(report.count, 5)
        self.assertTrue(report.changed)

    def test_every_assignment_line_survives_verbatim(self):
        report = _organize(FIXTURE)
        rendered = report.content.decode("utf-8")
        for line in FIXTURE.splitlines():
            if line.startswith("export "):
                self.assertIn(line, rendered)

    def test_own_comment_travels_with_its_key(self):
        rendered = _organize(FIXTURE).content.decode("utf-8").splitlines()
        note = rendered.index("# keeps its own note")
        self.assertEqual(rendered[note + 1], "export WP_ORG_SVN_PASS='svn-pass'")

    def test_rerun_is_stable_and_does_not_duplicate_banners(self):
        once = _organize(FIXTURE).content.decode("utf-8")
        twice = _organize(once)
        self.assertFalse(twice.changed)
        self.assertEqual(twice.content.decode("utf-8"), once)

    def test_mixed_newlines_refuse_rather_than_normalize(self):
        with self.assertRaises(SecretParseError):
            _organize("A_TOKEN='one'\r\nB_TOKEN='two'\n")

    def test_report_never_contains_a_value(self):
        report = _organize(FIXTURE)
        for _, keys in report.groups:
            for key in keys:
                self.assertNotIn("key", key.lower().replace("_key", ""))
        self.assertNotIn("prod-key", repr(report.groups))

    def test_exact_key_wins_over_prefix(self):
        exact = (*GROUPS, SecretGroup(identifier="x", title="X", keys=("CLOUDFLARE_ACCOUNT_ID",)))
        self.assertEqual(classify("CLOUDFLARE_ACCOUNT_ID", exact).identifier, "x")
        self.assertEqual(classify("CLOUDFLARE_API_TOKEN", exact).identifier, "edge")
        self.assertEqual(classify("GH_FINE_GRAINED_TOKEN").identifier, "publishing")
        self.assertIsNone(classify("SOME_UNKNOWN_THING"))


ACME = {"identifier": "acme-api", "title": "Acme API keys",
        "blurb": ["Dev and production keys."], "keys": ["ACME_TOKEN"], "prefixes": ["ACME_API_"]}


class TestConfiguredGroups(unittest.TestCase):
    def test_machine_group_files_its_keys_before_built_in_groups(self):
        groups = (*machine_groups({"secret_organizer": {"groups": [ACME]}}), *GROUPS)
        report = organize(parse_document(
            (FIXTURE + "export ACME_API_SECRET='a'\nexport ACME_TOKEN='b'\n").encode()), groups)
        listed = dict(report.groups)
        self.assertEqual(report.groups[0][0], "Acme API keys")
        self.assertEqual(listed["Acme API keys"], ["ACME_API_SECRET", "ACME_TOKEN"])
        rendered = report.content.decode()
        self.assertIn("# Acme API keys", rendered)
        self.assertIn("# Dev and production keys.", rendered)
        self.assertNotIn("'a'", repr(report.groups))

    def test_machine_group_wins_a_tie_with_a_built_in_prefix(self):
        group = dict(ACME, keys=[], prefixes=["CLOUDFLARE_"])
        groups = (*machine_groups({"secret_organizer": {"groups": [group]}}), *GROUPS)
        self.assertEqual(classify("CLOUDFLARE_API_TOKEN", groups).identifier, "acme-api")

    def test_unset_config_adds_nothing(self):
        for config in (None, {}, {"secret_organizer": {}}):
            self.assertEqual(machine_groups(config), ())
            self.assertEqual(machine_zshrc_migrate(config), frozenset())

    def test_invalid_groups_refuse(self):
        bad = [
            {"secret_organizer": []},
            {"secret_organizer": {"groups": {}}},
            {"secret_organizer": {"groups": [dict(ACME, identifier="Acme")]}},
            {"secret_organizer": {"groups": [dict(ACME, identifier="edge")]}},
            {"secret_organizer": {"groups": [ACME, ACME]}},
            {"secret_organizer": {"groups": [dict(ACME, title="two\nlines")]}},
            {"secret_organizer": {"groups": [dict(ACME, title="Ungrouped")]}},
            {"secret_organizer": {"groups": [ACME, dict(ACME, identifier="other")]}},
            {"secret_organizer": {"groups": [dict(ACME, keys=["lower"])]}},
            {"secret_organizer": {"groups": [dict(ACME, keys=[], prefixes=[])]}},
            {"secret_organizer": {"groups": [dict(ACME, extra=1)]}},
            {"secret_organizer": {"groups": [dict(ACME, blurb="not a list")]}},
        ]
        for config in bad:
            with self.subTest(config=config), self.assertRaises(SecretOrganizerConfigError):
                machine_groups(config)
        with self.assertRaises(SecretOrganizerConfigError):
            machine_zshrc_migrate({"secret_organizer": {"zshrc_migrate": ["bad name"]}})

    def test_setting_is_registered_and_inert(self):
        from sandbox.config.manifest import MACHINE_CONFIG_PROVIDERS, apply_machine_config
        owners = {item[0]: item[2] for item in MACHINE_CONFIG_PROVIDERS}
        self.assertEqual(owners["secret_organizer"], "sandbox.secrets.organizer")
        self.assertNotIn("secret_organizer", apply_machine_config({}))
        resolved = apply_machine_config({"secret_organizer": {"groups": [ACME],
                                                              "zshrc_migrate": ["B_KEY", "A_KEY"]}})
        self.assertEqual(resolved["secret_organizer"]["groups"][0]["identifier"], "acme-api")
        self.assertEqual(resolved["secret_organizer"]["zshrc_migrate"], ["A_KEY", "B_KEY"])
        bad = {"secret_organizer": {"groups": "bad"}}
        self.assertEqual(apply_machine_config(bad)["secret_organizer"], {"groups": "bad"})

    def test_configured_groups_read_the_local_file(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sandbox.local.yml"
            path.write_text("secret_organizer:\n  groups:\n    - identifier: acme-api\n"
                            "      title: Acme\n      keys: [ACME_TOKEN]\n")
            with mock.patch("sandbox.core._paths.CONFIG_LOCAL", path):
                self.assertEqual(configured_groups()[0].identifier, "acme-api")
                path.write_text("secret_organizer: [\n")
                with self.assertRaises(SecretOrganizerConfigError):
                    configured_groups()


class TestOrganizeService(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.personal = self.root / "personal"
        self.personal.write_text(FIXTURE)
        self.personal.chmod(0o600)
        self.json_source = self.root / "creds.json"
        self.json_source.write_text('{"token": "value"}')
        self.json_source.chmod(0o600)
        self.registry = SourceRegistry(
            self.root,
            {"creds": {"path": "creds.json", "format": "json"}},
            personal_path=self.personal,
        )
        self.service = SecretService(
            self.registry, SecretAudit(self.root / "audit.log"),
            revision_key_path=self.root / "revision.key",
        )

    def tearDown(self):
        self.tmp.cleanup()

    def test_report_only_by_default(self):
        result = self.service.organize("personal")
        self.assertTrue(result["changed"])
        self.assertFalse(result["applied"])
        self.assertEqual(self.personal.read_text(), FIXTURE)

    def test_apply_rewrites_and_preserves_permissions(self):
        result = self.service.organize("personal", apply=True)
        self.assertTrue(result["applied"])
        content = self.personal.read_text()
        self.assertIn("# Cloudflare and tunnels", content)
        self.assertIn("export OPENAI_API_KEY='prod-key'", content)
        self.assertEqual(self.personal.stat().st_mode & 0o777, 0o600)
        again = self.service.organize("personal", apply=True)
        self.assertFalse(again["changed"])

    def test_stale_revision_refuses_to_write(self):
        with self.assertRaises(SecretBrokerError) as caught:
            self.service.organize("personal", apply=True, expected_revision="r1_stale")
        self.assertEqual(caught.exception.code, "revision_conflict")
        self.assertEqual(self.personal.read_text(), FIXTURE)

    def test_non_dotenv_source_is_refused(self):
        with self.assertRaises(SecretBrokerError) as caught:
            self.service.organize("creds")
        self.assertEqual(caught.exception.code, "organize_unsupported")

    def test_mcp_surface_is_denied(self):
        with self.assertRaises(SecretBrokerError) as caught:
            self.service.organize("personal", surface="mcp")
        self.assertEqual(caught.exception.code, "organize_denied")

    def test_invalid_machine_config_refuses_with_a_bounded_code(self):
        path = self.root / "sandbox.local.yml"
        path.write_text("secret_organizer:\n  groups: [{identifier: edge, title: x, keys: [A]}]\n")
        before = self.personal.read_bytes()
        with mock.patch("sandbox.core._paths.CONFIG_LOCAL", path), \
                self.assertRaises(SecretBrokerError) as caught:
            self.service.organize("personal", apply=True)
        self.assertEqual(caught.exception.code, "organizer_config_invalid")
        self.assertEqual(self.personal.read_bytes(), before)

    def test_targeted_set_preserves_group_structure(self):
        from sandbox.core import _secrets

        self.service.organize("personal", apply=True)
        _secrets.write_secret("CLOUDFLARE_ACCOUNT_ID", "account-id", self.personal)
        _secrets.write_secret("OPENAI_API_KEY", "rotated", self.personal)
        content = self.personal.read_text()
        self.assertIn("# Cloudflare and tunnels", content)
        self.assertIn("export OPENAI_API_KEY=rotated", content)
        self.assertEqual(_secrets.read_secret_file(self.personal)["CLOUDFLARE_ACCOUNT_ID"],
                         "account-id")


if __name__ == "__main__":
    unittest.main()
