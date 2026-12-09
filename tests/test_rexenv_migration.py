"""Docker to RexEnv migration: export outside instance state, new label, no source deletion."""

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from sandbox.runtimes.rexenv import data, migration
from sandbox.runtimes.rexenv.client import RunResult
from sandbox.runtimes.rexenv.migration import MigrationError

NATIVE = "sb-demo-rex.rex"
NEW_URL = "http://demo-rex.localhost:28088"
OLD_URL = "https://demo.tst"


_NO_REXENV = mock.patch("sandbox.runtimes.rexenv.client._installed_config", return_value=None)


def setUpModule():
    # Independent of any RexEnv installed on the machine running the tests.
    _NO_REXENV.start()


def tearDownModule():
    _NO_REXENV.stop()


class FakeClient:
    def __init__(self, wp_dir, *, fail=(), home=NEW_URL, plugins=("akismet", "xspeed"),
                 users="2"):
        self.wp_dir = Path(wp_dir)
        self.fail = set(fail)
        self.home = home
        self.plugins = plugins
        self.users = users
        self.runs = []

    def rex(self, *argv, timeout=120):
        return {"sites": [{"id": "rex-7", "domain": NATIVE, "path": str(self.wp_dir)}]}

    def run(self, key, argv, *, cwd, timeout, env=None, paths=()):
        self.runs.append(list(argv))
        words = argv[2:]
        verb = " ".join(words[:2])
        if verb in self.fail:
            return RunResult(1, "", f"Error: {verb}", "unit")
        if verb == "option get":
            return RunResult(0, self.home + "\n", "", "unit")
        if verb == "plugin list":
            return RunResult(0, json.dumps([{"name": n} for n in self.plugins]), "", "unit")
        if verb == "user list":
            return RunResult(0, self.users + "\n", "", "unit")
        if verb == "search-replace " + OLD_URL:
            return RunResult(0, "12\n", "", "unit")
        return RunResult(0, "", "", "unit")

    def verbs(self):
        return [" ".join(run[2:4]) for run in self.runs]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.home = root / "home"
        self.source_state = self.home / "runtime" / "instances" / "demo"
        self.source_wp = self.source_state / "wp"
        self.snapshots = self.home / "runtime" / "snapshots" / "demo"
        uploads = self.source_wp / "wp-content" / "uploads"
        (uploads / "2026").mkdir(parents=True)
        (uploads / "2026" / "a.jpg").write_bytes(b"jpeg")
        (uploads / "b.txt").write_text("b")
        self.snapshots.mkdir(parents=True)
        self.target_wp = self.home / "runtime" / "instances" / "demo-rex" / "wp"
        (self.target_wp / "wp-content" / "uploads").mkdir(parents=True)
        (self.target_wp / "wp-content" / "uploads" / "stock.png").write_bytes(b"png")
        self.export = root / "exports" / "demo-to-rex"
        self.roots = [self.source_state, self.snapshots]
        self.binding = {"native_name": NATIVE, "site_id": "rex-7", "canonical_url": NEW_URL}
        self.source_files_before = self.snapshot_tree(self.source_state)

    @staticmethod
    def snapshot_tree(root):
        return sorted((str(p.relative_to(root)), p.read_bytes() if p.is_file() else None)
                      for p in root.rglob("*"))

    def dump(self, path):
        path.write_text("INSERT INTO wp_options VALUES ('home','https://demo.tst');\n")

    def export_fn(self, path):
        return migration.export_docker_source(
            self.source_wp, path, dump_db=self.dump, source_url=OLD_URL, source_label="",
            facts={"active_plugins": ["akismet"], "users": 2})


class TestValidation(Base):
    def test_export_inside_or_around_instance_state_is_refused(self):
        for path in (self.source_state / "export", self.snapshots / "migrate", self.snapshots,
                     self.home / "runtime"):
            with self.subTest(path=path), self.assertRaises(MigrationError) as caught:
                migration.validate_export_dir(path, self.roots)
            self.assertEqual(caught.exception.code, "export_inside_instance_state")
        self.assertEqual(migration.validate_export_dir(self.export, self.roots), self.export)

    def test_no_roots_relative_and_non_empty_exports_are_refused(self):
        with self.assertRaises(MigrationError) as caught:
            migration.validate_export_dir(self.export, [])
        self.assertEqual(caught.exception.code, "export_roots_missing")
        with self.assertRaises(MigrationError) as caught:
            migration.validate_export_dir("exports/x", self.roots)
        self.assertEqual(caught.exception.code, "export_dir_not_absolute")
        self.export.mkdir(parents=True)
        (self.export / "old.sql").write_text("x")
        with self.assertRaises(MigrationError) as caught:
            migration.validate_export_dir(self.export, self.roots)
        self.assertEqual(caught.exception.code, "export_dir_not_empty")

    def test_symlinked_export_into_instance_state_is_refused(self):
        link = Path(self.tmp.name) / "sneaky"
        link.symlink_to(self.snapshots)
        with self.assertRaises(MigrationError) as caught:
            migration.validate_export_dir(link / "x", self.roots)
        self.assertEqual(caught.exception.code, "export_inside_instance_state")

    def test_target_label_must_be_new(self):
        with self.assertRaises(MigrationError) as caught:
            migration.validate_target_label("", "", ())
        self.assertEqual(caught.exception.code, "target_label_invalid")
        with self.assertRaises(MigrationError) as caught:
            migration.validate_target_label("qa", "qa", ())
        self.assertEqual(caught.exception.code, "target_is_source")
        with self.assertRaises(MigrationError) as caught:
            migration.validate_target_label(None, "rex", ("rex",))
        self.assertEqual(caught.exception.code, "target_label_in_use")
        self.assertEqual(migration.validate_target_label(None, "rex", (None, "qa")), "rex")


class TestExportImportVerify(Base):
    def test_export_writes_checksummed_db_and_uploads(self):
        manifest = self.export_fn(self.export)
        loaded = migration.load_export(self.export)
        self.assertEqual(loaded["db_sha256"], data.sha256_file(self.export / "db.sql"))
        self.assertEqual(loaded["uploads_sha256"], data.sha256_file(self.export / "uploads.tar.gz"))
        self.assertEqual(manifest["uploads_files"], 2)
        self.assertEqual(manifest["source_url"], OLD_URL)
        self.assertEqual(self.snapshot_tree(self.source_state), self.source_files_before)

    def test_export_is_readable_to_the_instance_group(self):
        # The import runs as the instance user: it reads the dump through the group.
        fchowns = []
        with mock.patch.object(data, "instance_gid", return_value=4242), \
                mock.patch.object(data.os, "getgroups", return_value=[4242]), \
                mock.patch.object(data.os, "fchown", side_effect=lambda fd, uid, gid: fchowns.append(gid)):
            self.export_fn(self.export)
        self.assertEqual(fchowns, [4242])
        self.assertEqual(oct(os.stat(self.export).st_mode & 0o7777), "0o2750")

    def test_validation_refuses_an_export_the_run_unit_cannot_see(self):
        with mock.patch.object(migration, "allowed_roots", return_value=(str(self.home),)), \
                self.assertRaises(MigrationError) as caught:
            migration.validate_export_dir(self.export, self.roots)
        self.assertEqual(caught.exception.code, "export_dir_unreachable")

    def test_import_refuses_an_export_the_run_unit_cannot_see(self):
        self.export_fn(self.export)
        client = FakeClient(self.target_wp)
        with mock.patch.object(migration, "allowed_roots", return_value=(str(self.home),)), \
                self.assertRaises(MigrationError) as caught:
            migration.import_into_rexenv(client, self.binding, self.target_wp, self.export,
                                         old_url=OLD_URL)
        self.assertEqual(caught.exception.code, "export_dir_unreachable")
        self.assertEqual(client.runs, [])

    def test_tampered_export_is_refused(self):
        self.export_fn(self.export)
        (self.export / "db.sql").write_text("DROP DATABASE wordpress;")
        with self.assertRaises(MigrationError) as caught:
            migration.load_export(self.export)
        self.assertEqual(caught.exception.code, "export_checksum_mismatch")

    def test_import_resets_imports_pins_urls_and_search_replaces(self):
        self.export_fn(self.export)
        client = FakeClient(self.target_wp)
        result = migration.import_into_rexenv(client, self.binding, self.target_wp, self.export,
                                              old_url=OLD_URL + "/")
        self.assertEqual(client.verbs(), ["db reset", "db import", "config set", "config set",
                                          f"search-replace {OLD_URL}"])
        self.assertEqual(client.runs[2][4:], ["WP_HOME", NEW_URL, "--type=constant"])
        self.assertEqual(client.runs[3][4:], ["WP_SITEURL", NEW_URL, "--type=constant"])
        self.assertEqual(client.runs[4][2:], ["search-replace", OLD_URL, NEW_URL, "--all-tables",
                                              "--precise", "--format=count"])
        self.assertEqual(result["replacements"], "12")
        uploads = self.target_wp / "wp-content" / "uploads"
        self.assertTrue((uploads / "2026" / "a.jpg").exists())
        self.assertFalse((uploads / "stock.png").exists())

    def test_verify_compares_home_plugins_users_uploads_and_http(self):
        self.export_fn(self.export)
        client = FakeClient(self.target_wp)
        migration.import_into_rexenv(client, self.binding, self.target_wp, self.export,
                                     old_url=OLD_URL)
        export = migration.load_export(self.export)
        probed = []
        report = migration.verify_rexenv_target(
            client, self.binding, self.target_wp, export,
            http_probe=lambda url: probed.append(url) or 200)
        self.assertTrue(report["ok"], report)
        self.assertEqual(probed, [f"{NEW_URL}/", f"{NEW_URL}/wp-login.php"])
        failing = migration.verify_rexenv_target(
            FakeClient(self.target_wp, plugins=("xspeed",), users="1", home=OLD_URL),
            self.binding, self.target_wp, export, http_probe=lambda url: 302)
        failed = {c["name"] for c in failing["checks"] if not c["ok"]}
        self.assertEqual(failed, {"home_url", "plugins", "users", "http_home", "http_login"})


class TestOrchestration(Base):
    def run_migration(self, client, **overrides):
        created = []

        def create(label):
            created.append(label)
            return {"client": client, "binding": self.binding, "wp_dir": self.target_wp}
        kwargs = dict(source_label="", target_label="demo-rex", export_dir=self.export,
                      forbidden_roots=self.roots, existing_labels=("",),
                      export_source_fn=self.export_fn, create_target_fn=create,
                      verify_target_fn=lambda target, export: migration.verify_rexenv_target(
                          target["client"], target["binding"], Path(target["wp_dir"]), export,
                          http_probe=lambda url: 200))
        kwargs.update(overrides)
        return migration.migrate_docker_to_rexenv(**kwargs), created

    def test_successful_migration_leaves_the_source_for_a_separate_delete(self):
        report, created = self.run_migration(FakeClient(self.target_wp))
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["completed"], list(migration.STAGES))
        self.assertEqual(created, ["demo-rex"])
        self.assertEqual(report["source"], {"label": "", "runtime": "docker", "modified": False,
                                            "deleted": False})
        self.assertIn("separate, confirmed step", report["next_step"])
        self.assertEqual(self.snapshot_tree(self.source_state), self.source_files_before)
        self.assertTrue((self.export / "db.sql").exists())

    def test_export_inside_state_stops_before_any_effect(self):
        calls = []
        report, created = self.run_migration(
            FakeClient(self.target_wp), export_dir=self.snapshots / "migrate",
            export_source_fn=lambda path: calls.append(path))
        self.assertFalse(report["ok"])
        self.assertEqual((report["stage"], report["error"]["code"]),
                         ("validate", "export_inside_instance_state"))
        self.assertEqual((calls, created), ([], []))
        self.assertFalse((self.snapshots / "migrate").exists())

    def test_reusing_the_source_label_is_refused(self):
        report, created = self.run_migration(FakeClient(self.target_wp), source_label="demo-rex")
        self.assertEqual(report["error"]["code"], "target_is_source")
        self.assertEqual(created, [])

    def test_failures_never_delete_the_source(self):
        cases = {
            "import": (FakeClient(self.target_wp, fail={"db import"}), "restore_db_import_failed"),
            "verify": (FakeClient(self.target_wp, users="9"), "verification_failed"),
        }
        for stage, (client, code) in cases.items():
            with self.subTest(stage=stage):
                export = Path(self.tmp.name) / f"exports-{stage}"
                report, _ = self.run_migration(client, export_dir=export)
                self.assertFalse(report["ok"])
                self.assertEqual((report["stage"], report["error"]["code"]), (stage, code))
                self.assertFalse(report["source"]["deleted"])
                self.assertIn("unchanged", report["next_step"])
                self.assertIn("left for inspection", report["next_step"])
                self.assertEqual(self.snapshot_tree(self.source_state), self.source_files_before)

    def test_a_target_inside_source_state_is_refused(self):
        def create(label):
            return {"client": FakeClient(self.source_wp), "binding": self.binding,
                    "wp_dir": self.source_wp}
        report, _ = self.run_migration(FakeClient(self.source_wp), create_target_fn=create)
        self.assertEqual((report["stage"], report["error"]["code"]), ("create", "target_is_source"))
        self.assertEqual(self.snapshot_tree(self.source_state), self.source_files_before)

    def test_a_target_without_site_id_is_refused(self):
        def create(label):
            return {"client": FakeClient(self.target_wp), "wp_dir": self.target_wp,
                    "binding": {"native_name": NATIVE, "site_id": ""}}
        report, _ = self.run_migration(FakeClient(self.target_wp), create_target_fn=create)
        self.assertEqual(report["error"]["code"], "rexenv_binding_incomplete")


if __name__ == "__main__":
    unittest.main()
