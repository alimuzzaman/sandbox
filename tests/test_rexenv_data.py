"""RexEnv data operations: snapshot, restore, db, logs, mail, constants, licensing."""

import io
import json
import os
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest import mock
import urllib.error

from sandbox.runtimes.rexenv import data
from sandbox.runtimes.rexenv.client import RunResult
from sandbox.runtimes.rexenv.data import DataError

NATIVE = "sb-demo.rex"
SECRET = "s3cr3t-license-value"


class FakeClient:
    """Stands in for RexClient: lists one site and simulates wp-cli effects."""

    def __init__(self, wp_dir, *, site_id="site-1", fail=(), sites=None, stderr=""):
        self.wp_dir = Path(wp_dir)
        self.site_id = site_id
        self.fail = set(fail)
        self.sites = sites
        self.stderr = stderr
        self.rex_calls = []
        self.runs = []

    def rex(self, *argv, timeout=120):
        self.rex_calls.append(argv)
        if self.sites is not None:
            return {"sites": self.sites}
        return {"sites": [{"id": self.site_id, "domain": NATIVE, "path": str(self.wp_dir),
                           "php_version": "8.3"},
                          {"id": "other", "domain": "miu-site.rex", "path": "/srv/x"}]}

    def run(self, key, argv, *, cwd, timeout, env=None, paths=()):
        self.runs.append({"key": key, "argv": list(argv), "cwd": cwd, "paths": tuple(paths)})
        words = argv[2:]
        verb = " ".join(words[:2])
        if verb in self.fail:
            return RunResult(1, "", self.stderr or f"Error: {verb} broke", "unit")
        if verb == "db export":
            Path(words[2]).write_text("CREATE TABLE wp_options (x int);\n")
        return RunResult(0, "", "", "unit")

    def verbs(self):
        return [" ".join(run["argv"][2:4]) for run in self.runs]


class Base(unittest.TestCase):
    def setUp(self):
        no_rexenv = mock.patch("sandbox.runtimes.rexenv.client._installed_config", return_value=None)
        no_rexenv.start()
        self.addCleanup(no_rexenv.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.wp_dir = root / "wp"
        self.uploads = self.wp_dir / "wp-content" / "uploads"
        (self.uploads / "2026" / "12").mkdir(parents=True)
        (self.uploads / "2026" / "12" / "a.jpg").write_bytes(b"jpeg")
        (self.uploads / "b.txt").write_text("b")
        self.snapshots = root / "snapshots"
        self.binding = {"native_name": NATIVE, "site_id": "site-1",
                        "canonical_url": "http://demo.localhost:28088", "php_version": "8.3"}

    def client(self, **kwargs):
        return FakeClient(self.wp_dir, **kwargs)


class TestBinding(Base):
    def test_missing_or_empty_site_id_refuses_before_any_call(self):
        client = self.client()
        for binding in ({"native_name": NATIVE}, {"native_name": NATIVE, "site_id": ""},
                        {"native_name": NATIVE, "site_id": None}):
            with self.subTest(binding=binding), self.assertRaises(DataError) as caught:
                data.snapshot(client, binding, self.wp_dir, self.snapshots, "one")
            self.assertEqual(caught.exception.code, "rexenv_binding_incomplete")
        self.assertEqual(client.runs, [])

    def test_only_sandbox_native_names_are_accepted(self):
        with self.assertRaises(DataError) as caught:
            data.verify_site(self.client(), {"native_name": "miu-site.rex", "site_id": "other"})
        self.assertEqual(caught.exception.code, "rexenv_binding_invalid")

    def test_site_id_and_docroot_must_match_rex_site_list(self):
        with self.assertRaises(DataError) as caught:
            data.verify_site(self.client(site_id="site-2"), self.binding, self.wp_dir)
        self.assertEqual(caught.exception.code, "rexenv_site_mismatch")
        with self.assertRaises(DataError) as caught:
            data.verify_site(self.client(), self.binding, Path(self.tmp.name) / "elsewhere")
        self.assertEqual(caught.exception.code, "rexenv_site_mismatch")
        with self.assertRaises(DataError) as caught:
            data.verify_site(self.client(sites=[]), self.binding, self.wp_dir)
        self.assertEqual(caught.exception.code, "rexenv_site_missing")
        site = data.verify_site(self.client(), self.binding, self.wp_dir)
        self.assertEqual(site["id"], "site-1")


class TestSnapshotRestore(Base):
    def test_full_snapshot_records_complete_coverage_and_checksums(self):
        client = self.client()
        result = data.snapshot(client, self.binding, self.wp_dir, self.snapshots, "one")
        self.assertEqual(result["coverage"], "complete")
        folder, manifest = data.load_manifest(self.snapshots, "one")
        self.assertEqual(manifest["coverage"], "complete")
        self.assertEqual(manifest["site_id"], "site-1")
        self.assertEqual(manifest["native_name"], NATIVE)
        self.assertEqual(manifest["db_sha256"], data.sha256_file(folder / data.DB_FILE))
        self.assertEqual(manifest["uploads_sha256"], data.sha256_file(folder / data.UPLOADS_FILE))
        self.assertEqual(manifest["uploads"]["files"], 2)
        export = client.runs[0]["argv"]
        self.assertEqual(export[:4], ["wp", f"--path={self.wp_dir}", "db", "export"])
        self.assertEqual(client.runs[0]["cwd"], str(self.wp_dir))
        self.assertEqual([p.name for p in self.snapshots.iterdir()], ["one"])

    def test_snapshot_folders_belong_to_the_instance_group(self):
        # mysqldump runs as the instance user: it writes staging through the
        # group, and may only pass through the root and read a finished one.
        groups, fchowns = [], []
        with mock.patch.object(data, "instance_gid", return_value=4242), \
                mock.patch.object(data.os, "getgroups", return_value=[4242]), \
                mock.patch.object(data.os, "fchown", side_effect=lambda fd, uid, gid: fchowns.append(gid)):
            client = self.client()
            real_run = client.run

            def run(key, argv, **kwargs):
                staging = Path(argv[argv.index("export") + 1]).parent
                groups.append(oct(os.stat(staging).st_mode & 0o7777))
                return real_run(key, argv, **kwargs)
            client.run = run
            data.snapshot(client, self.binding, self.wp_dir, self.snapshots, "s1")
        self.assertEqual(groups, ["0o2770"])
        self.assertEqual(set(fchowns), {4242})  # the mock never changes the group
        for folder in (self.snapshots, self.snapshots / "s1"):
            self.assertEqual(oct(os.stat(folder).st_mode & 0o7777), "0o2750")

    def test_reading_a_snapshot_takes_group_write_off_older_ones(self):
        # 7874c315e published snapshots at 2770 to the instance group.
        data.snapshot(self.client(), self.binding, self.wp_dir, self.snapshots, "old")
        for folder in (self.snapshots, self.snapshots / "old"):
            os.chmod(folder, 0o2770)
        data.load_manifest(self.snapshots, "old")
        for folder in (self.snapshots, self.snapshots / "old"):
            self.assertEqual(oct(os.stat(folder).st_mode & 0o7777), "0o2750")

    def test_a_file_planted_in_staging_stops_the_snapshot(self):
        client = self.client()
        real_run = client.run

        def run(key, argv, **kwargs):
            result = real_run(key, argv, **kwargs)
            (Path(argv[argv.index("export") + 1]).parent / "planted.php").write_text("x")
            return result
        client.run = run
        with self.assertRaises(DataError) as caught:
            data.snapshot(client, self.binding, self.wp_dir, self.snapshots, "s1")
        self.assertEqual(caught.exception.code, "snapshot_staging_unsafe")
        self.assertEqual(os.listdir(self.snapshots), [])

    def test_folder_sharing_never_follows_a_symlink(self):
        target = Path(self.tmp.name) / "sandbox.local.yml"
        target.write_text("x")
        os.chmod(target, 0o600)
        link = Path(self.tmp.name) / "swapped"
        link.symlink_to(target)
        with self.assertRaises(OSError):
            data._share_with_instance(link)
        self.assertEqual(oct(os.stat(target).st_mode & 0o7777), "0o600")

    def test_a_group_this_process_lacks_is_named(self):
        with mock.patch.object(data, "instance_gid", return_value=4242), \
                mock.patch.object(data.os, "getgroups", return_value=[]), \
                self.assertRaises(DataError) as caught:
            data.snapshot(self.client(), self.binding, self.wp_dir, self.snapshots, "s1")
        self.assertEqual(caught.exception.code, "rexenv_group_not_active")

    def test_hashing_refuses_a_fifo(self):
        fifo = Path(self.tmp.name) / "db.sql"
        os.mkfifo(fifo)
        with self.assertRaises(DataError) as caught:
            data.sha256_file(fifo)
        self.assertEqual(caught.exception.code, "file_unsafe")

    def test_db_only_snapshot_is_never_labelled_complete(self):
        data.snapshot(self.client(), self.binding, self.wp_dir, self.snapshots, "db",
                      db_only=True)
        folder, manifest = data.load_manifest(self.snapshots, "db")
        self.assertEqual(manifest["coverage"], "db_only")
        self.assertIsNone(manifest["uploads_sha256"])
        self.assertFalse((folder / data.UPLOADS_FILE).exists())

    def test_snapshot_refuses_bad_names_and_existing_snapshots(self):
        for name in ("..", "a/b", "", "x" * 65):
            with self.subTest(name=name), self.assertRaises(DataError):
                data.snapshot(self.client(), self.binding, self.wp_dir, self.snapshots, name)
        data.snapshot(self.client(), self.binding, self.wp_dir, self.snapshots, "@install")
        with self.assertRaises(DataError) as caught:
            data.snapshot(self.client(), self.binding, self.wp_dir, self.snapshots, "@install")
        self.assertEqual(caught.exception.code, "snapshot_exists")
        data.snapshot(self.client(), self.binding, self.wp_dir, self.snapshots, "@install",
                      replace=True)

    def test_failed_export_leaves_no_partial_snapshot(self):
        with self.assertRaises(DataError) as caught:
            data.snapshot(self.client(fail={"db export"}), self.binding, self.wp_dir,
                          self.snapshots, "one")
        self.assertEqual(caught.exception.code, "snapshot_db_export_failed")
        self.assertEqual(list(self.snapshots.iterdir()), [])

    def test_escaping_upload_symlinks_are_not_archived(self):
        os.symlink("/etc/passwd", self.uploads / "escape")
        os.symlink("2026/12/a.jpg", self.uploads / "inside")
        result = data.snapshot(self.client(), self.binding, self.wp_dir, self.snapshots, "one")
        self.assertEqual(result["uploads_skipped"], ["escape"])
        with tarfile.open(self.snapshots / "one" / data.UPLOADS_FILE) as tar:
            names = tar.getnames()
        self.assertIn("inside", names)
        self.assertNotIn("escape", names)

    def test_restore_resets_imports_and_swaps_uploads(self):
        data.snapshot(self.client(), self.binding, self.wp_dir, self.snapshots, "one")
        (self.uploads / "b.txt").unlink()
        (self.uploads / "new.txt").write_text("later")
        client = self.client()
        result = data.restore(client, self.binding, self.wp_dir, self.snapshots, "one")
        self.assertEqual((result["db"], result["uploads"]), ("restored", "restored"))
        self.assertEqual(client.verbs(), ["db reset", "db import"])
        self.assertIn("--yes", client.runs[0]["argv"])
        self.assertTrue((self.uploads / "b.txt").exists())
        self.assertFalse((self.uploads / "new.txt").exists())
        leftovers = [p.name for p in (self.wp_dir / "wp-content").iterdir()]
        self.assertEqual(leftovers, ["uploads"])

    def test_db_only_restore_leaves_uploads_alone(self):
        data.snapshot(self.client(), self.binding, self.wp_dir, self.snapshots, "db",
                      db_only=True)
        (self.uploads / "new.txt").write_text("later")
        result = data.restore(self.client(), self.binding, self.wp_dir, self.snapshots, "db")
        self.assertEqual(result["uploads"], "unchanged")
        self.assertTrue((self.uploads / "new.txt").exists())

    def test_tampered_snapshot_refuses_before_mutating(self):
        data.snapshot(self.client(), self.binding, self.wp_dir, self.snapshots, "one")
        (self.snapshots / "one" / data.DB_FILE).write_text("DROP DATABASE x;")
        client = self.client()
        with self.assertRaises(DataError) as caught:
            data.restore(client, self.binding, self.wp_dir, self.snapshots, "one")
        self.assertEqual(caught.exception.code, "snapshot_checksum_mismatch")
        self.assertEqual(client.runs, [])

    def test_snapshot_of_another_incarnation_refuses_unless_allowed(self):
        data.snapshot(self.client(), self.binding, self.wp_dir, self.snapshots, "one")
        binding = {**self.binding, "site_id": "site-2"}
        with self.assertRaises(DataError) as caught:
            data.restore(self.client(site_id="site-2"), binding, self.wp_dir, self.snapshots, "one")
        self.assertEqual(caught.exception.code, "snapshot_site_mismatch")
        data.restore(self.client(site_id="site-2"), binding, self.wp_dir, self.snapshots, "one",
                     allow_other_site=True)

    def test_import_failure_reports_the_database_was_reset(self):
        data.snapshot(self.client(), self.binding, self.wp_dir, self.snapshots, "one")
        with self.assertRaises(DataError) as caught:
            data.restore(self.client(fail={"db import"}), self.binding, self.wp_dir,
                         self.snapshots, "one")
        self.assertEqual(caught.exception.code, "restore_db_import_failed")
        self.assertTrue(caught.exception.details["database_reset"])
        self.assertTrue((self.uploads / "b.txt").exists())
        leftovers = [p.name for p in (self.wp_dir / "wp-content").iterdir()]
        self.assertEqual(leftovers, ["uploads"])

    def test_reset_restores_the_install_baseline(self):
        with self.assertRaises(DataError) as caught:
            data.reset(self.client(), self.binding, self.wp_dir, self.snapshots)
        self.assertEqual(caught.exception.code, "baseline_missing")
        data.snapshot(self.client(), self.binding, self.wp_dir, self.snapshots, "@install")
        result = data.reset(self.client(), self.binding, self.wp_dir, self.snapshots)
        self.assertTrue(result["reset"])
        self.assertEqual(result["name"], "@install")


def write_archive(path, entries):
    with tarfile.open(path, "w:gz") as tar:
        for name, kind, value in entries:
            info = tarfile.TarInfo(name)
            if kind == "file":
                info.size = len(value)
                tar.addfile(info, io.BytesIO(value))
            elif kind == "dir":
                info.type = tarfile.DIRTYPE
                tar.addfile(info)
            elif kind == "sym":
                info.type = tarfile.SYMTYPE
                info.linkname = value
                tar.addfile(info)
            elif kind == "hard":
                info.type = tarfile.LNKTYPE
                info.linkname = value
                tar.addfile(info)


class TestArchiveSafety(Base):
    def test_unsafe_members_are_refused(self):
        cases = {
            "dotdot": [("../evil.php", "file", b"x")],
            "absolute": [("/tmp/evil.php", "file", b"x")],
            "nested_dotdot": [("a/../../evil", "file", b"x")],
            "escaping_link": [("link", "sym", "../../wp-config.php")],
            "absolute_link": [("link", "sym", "/etc/passwd")],
            "through_link": [("dir", "sym", "."), ("dir/x", "sym", "..")],
            "write_through_link": [("sub", "dir", None), ("l", "sym", "sub"),
                                   ("l/x.php", "file", b"x")],
            "hardlink": [("h", "hard", "b.txt")],
            "duplicate": [("a", "file", b"1"), ("a", "file", b"2")],
        }
        for label, entries in cases.items():
            archive = Path(self.tmp.name) / f"{label}.tar.gz"
            write_archive(archive, entries)
            target = Path(self.tmp.name) / f"out-{label}"
            with self.subTest(label), self.assertRaises(DataError) as caught:
                data.extract_archive(archive, target)
            self.assertEqual(caught.exception.code, "archive_unsafe")
            self.assertFalse(target.exists())

    def test_restore_refuses_an_unsafe_archive_before_touching_the_database(self):
        data.snapshot(self.client(), self.binding, self.wp_dir, self.snapshots, "one")
        folder = self.snapshots / "one"
        write_archive(folder / data.UPLOADS_FILE, [("../../evil.php", "file", b"<?php")])
        manifest = json.loads((folder / data.MANIFEST).read_text())
        manifest["uploads_sha256"] = data.sha256_file(folder / data.UPLOADS_FILE)
        (folder / data.MANIFEST).write_text(json.dumps(manifest))
        client = self.client()
        with self.assertRaises(DataError) as caught:
            data.restore(client, self.binding, self.wp_dir, self.snapshots, "one")
        self.assertEqual(caught.exception.code, "archive_unsafe")
        self.assertEqual(client.runs, [])
        self.assertFalse((self.wp_dir / "evil.php").exists())

    def test_safe_archive_with_inside_link_extracts(self):
        archive = Path(self.tmp.name) / "ok.tar.gz"
        write_archive(archive, [("a", "dir", None), ("a/f.txt", "file", b"hi"),
                                ("l", "sym", "a/f.txt")])
        target = Path(self.tmp.name) / "out"
        self.assertEqual(data.extract_archive(archive, target), 1)
        self.assertEqual((target / "l").read_text(), "hi")


class TestDbQuery(Base):
    def test_reads_run_and_writes_need_mutate(self):
        client = self.client()
        data.db_query(client, self.binding, self.wp_dir, "SELECT option_value FROM wp_options")
        self.assertEqual(client.runs[0]["argv"][2:4], ["db", "query"])
        for sql in ("DELETE FROM wp_options", "select 1; drop table wp_users",
                    "SELECT * FROM wp_users INTO OUTFILE '/tmp/x'",
                    "WITH x AS (SELECT 1) DELETE FROM wp_posts",
                    "/* hi */ UPDATE wp_options SET x=1"):
            with self.subTest(sql=sql), self.assertRaises(DataError) as caught:
                data.db_query(client, self.binding, self.wp_dir, sql)
            self.assertEqual(caught.exception.code, "sql_write_refused")
        with self.assertRaises(DataError) as caught:
            data.db_query(client, self.binding, self.wp_dir, "FROB x")
        self.assertEqual(caught.exception.code, "sql_unrecognized")
        self.assertEqual(len(client.runs), 1)
        data.db_query(client, self.binding, self.wp_dir, "DELETE FROM wp_options", mutate=True)
        self.assertEqual(len(client.runs), 2)

    def test_wp_cli_runs_on_the_site_rexenv_php(self):
        client = self.client()
        with mock.patch.object(data, "php_paths", return_value=("/rex/php-8.3.36",)) as php:
            data.db_query(client, self.binding, self.wp_dir, "SELECT 1")
            data.apply_wp_constants(client, self.binding, self.wp_dir, {"WP_DEBUG": True})
            data.snapshot(client, self.binding, self.wp_dir, self.snapshots, "s1")
        php.assert_called_with("8.3")
        self.assertEqual({run["paths"] for run in client.runs}, {("/rex/php-8.3.36",)})

    def test_strings_do_not_trigger_the_write_guard(self):
        self.assertEqual(data.classify_sql("SELECT 'delete; drop' AS x"), "read")


class TestLogs(Base):
    def setUp(self):
        super().setUp()
        self.logs = Path(self.tmp.name) / "logs"
        self.logs.mkdir()

    def test_bounded_tail_of_an_allowlisted_source(self):
        (self.logs / "nginx-error.log").write_text("".join(f"line {i}\n" for i in range(500)))
        result = data.read_logs(self.binding, self.logs, lines=3)
        self.assertEqual(result["lines"], ["line 497", "line 498", "line 499"])
        self.assertTrue(result["shared"])
        self.assertTrue(result["truncated"])
        small = data.read_logs(self.binding, self.logs, lines=1000, max_bytes=30)
        self.assertLessEqual(sum(len(line) + 1 for line in small["lines"]), 30)
        self.assertEqual(small["lines"][-1], "line 499")

    def test_php_source_uses_the_binding_minor_and_wp_debug_the_site(self):
        (self.logs / "php-fpm-8.3.log").write_text("php\n")
        self.assertEqual(data.read_logs(self.binding, self.logs, source="php")["lines"], ["php"])
        (self.wp_dir / "wp-content" / "debug.log").write_text("debug\n")
        debug = data.read_logs(self.binding, self.logs, source="wp-debug", wp_dir=self.wp_dir)
        self.assertEqual((debug["lines"], debug["shared"]), (["debug"], False))

    def test_unknown_source_traversal_and_symlinks_are_refused(self):
        for source in ("../etc/passwd", "nginx-error.log", "docker"):
            with self.subTest(source=source), self.assertRaises(DataError) as caught:
                data.read_logs(self.binding, self.logs, source=source)
            self.assertEqual(caught.exception.code, "log_source_invalid")
        secret = Path(self.tmp.name) / "secret"
        secret.write_text("x")
        os.symlink(secret, self.logs / "nginx-error.log")
        with self.assertRaises(DataError) as caught:
            data.read_logs(self.binding, self.logs)
        self.assertEqual(caught.exception.code, "log_unsafe")

    def test_missing_file_is_reported_not_raised(self):
        result = data.read_logs(self.binding, self.logs, source="mariadb")
        self.assertEqual((result["exists"], result["lines"]), (False, []))


class FakeResponse(io.BytesIO):
    def __init__(self, body, status=200):
        super().__init__(body)
        self.status = status

    def getcode(self):
        return self.status


class TestMail(unittest.TestCase):
    def opener(self, body=b'{"messages": []}', status=200, error=None):
        calls = []

        def open_(request, timeout):
            calls.append((request.full_url, timeout))
            if error:
                raise error
            return FakeResponse(body, status)
        return open_, calls

    def test_list_and_get_use_the_mailpit_v1_api(self):
        opener, calls = self.opener()
        result = data.mail_list(limit=5, opener=opener)
        self.assertEqual(result["body"], {"messages": []})
        self.assertEqual(calls[0][0], "http://127.0.0.1:28025/api/v1/messages?limit=5")
        data.mail_get("Ab3_x-Y", opener=opener)
        self.assertEqual(calls[1][0], "http://127.0.0.1:28025/api/v1/message/Ab3_x-Y")

    def test_only_loopback_http_urls_are_accepted(self):
        opener, calls = self.opener()
        for url in ("http://10.0.0.5:28025", "https://127.0.0.1:28025", "http://example.com",
                    "http://localhost:28025", "http://user:pw@127.0.0.1:28025",
                    "http://127.0.0.1:28025/x?y=1"):
            with self.subTest(url=url), self.assertRaises(DataError) as caught:
                data.mail_list(url, opener=opener)
            self.assertEqual(caught.exception.code, "mailpit_url_invalid")
        data.mail_list("http://[::1]:28025", opener=opener)
        self.assertEqual(len(calls), 1)

    def test_message_ids_are_validated(self):
        opener, calls = self.opener()
        for message_id in ("../messages", "a/b", "", "x" * 65, "a?b"):
            with self.subTest(message_id=message_id), self.assertRaises(DataError):
                data.mail_get(message_id, opener=opener)
        self.assertEqual(calls, [])

    def test_unreachable_oversized_and_bad_replies_are_typed(self):
        opener, _ = self.opener(error=urllib.error.URLError("refused"))
        with self.assertRaises(DataError) as caught:
            data.mail_list(opener=opener)
        self.assertEqual(caught.exception.code, "mailpit_unreachable")
        opener, _ = self.opener(body=b"x" * 100)
        with self.assertRaises(DataError) as caught:
            data.mail_list(opener=opener, max_bytes=10)
        self.assertEqual(caught.exception.code, "mailpit_reply_too_large")
        opener, _ = self.opener(body=b"<html>")
        with self.assertRaises(DataError) as caught:
            data.mail_list(opener=opener)
        self.assertEqual(caught.exception.code, "mailpit_bad_reply")
        opener, _ = self.opener(status=404)
        with self.assertRaises(DataError) as caught:
            data.mail_get("abc", opener=opener)
        self.assertEqual(caught.exception.code, "mailpit_http_error")


class TestConstantsAndLicensing(Base):
    def test_constants_are_set_literally(self):
        client = self.client()
        data.apply_wp_constants(client, self.binding, self.wp_dir,
                                {"WP_HOME": "http://demo.localhost:28088", "WP_DEBUG": True,
                                 "LIMIT": 3})
        argvs = [run["argv"][2:] for run in client.runs]
        self.assertEqual(argvs[0], ["config", "set", "WP_HOME", "http://demo.localhost:28088",
                                    "--type=constant"])
        self.assertEqual(argvs[1], ["config", "set", "WP_DEBUG", "true", "--raw",
                                    "--type=constant"])
        self.assertEqual(argvs[2], ["config", "set", "LIMIT", "3", "--raw", "--type=constant"])

    def test_failures_never_carry_the_value(self):
        client = self.client(fail={"config set"},
                             stderr=f"Error: could not write {SECRET} to wp-config.php")
        with self.assertRaises(DataError) as caught:
            data.apply_wp_constants(client, self.binding, self.wp_dir, {"LICENSE_KEY": SECRET})
        self.assertNotIn(SECRET, str(caught.exception))
        self.assertNotIn(SECRET, json.dumps(caught.exception.to_payload()))
        self.assertIn("LICENSE_KEY", str(caught.exception))
        for name, value in (("bad-name", "x"), ("OK", "-flag"), ("OK", [1])):
            with self.subTest(name=name), self.assertRaises(DataError) as caught:
                data.apply_wp_constants(self.client(), self.binding, self.wp_dir, {name: value})
            if isinstance(value, str):
                self.assertNotIn(value, str(caught.exception))

    def test_licensing_file_is_group_readable_json(self):
        result = data.write_licensing_muplugin(self.wp_dir, "sandbox-licensing.json",
                                               {"key": SECRET})
        path = Path(result["path"])
        self.assertEqual(path.parent, self.wp_dir / "wp-content" / "mu-plugins")
        self.assertEqual(json.loads(path.read_text()), {"key": SECRET})
        self.assertEqual(path.stat().st_mode & 0o777, 0o640)

    def test_licensing_file_names_and_symlinks_are_refused(self):
        for name in ("../x.json", "x.php", ".hidden.json", "a/b.json"):
            with self.subTest(name=name), self.assertRaises(DataError) as caught:
                data.write_licensing_muplugin(self.wp_dir, name, {})
            self.assertEqual(caught.exception.code, "muplugin_name_invalid")
        mu = self.wp_dir / "wp-content" / "mu-plugins"
        mu.mkdir()
        outside = Path(self.tmp.name) / "outside.json"
        os.symlink(outside, mu / "link.json")
        with self.assertRaises(DataError) as caught:
            data.write_licensing_muplugin(self.wp_dir, "link.json", {"key": SECRET})
        self.assertEqual(caught.exception.code, "muplugin_unsafe")
        self.assertFalse(outside.exists())


if __name__ == "__main__":
    unittest.main()
