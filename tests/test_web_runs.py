import asyncio
import contextlib
import http.client
import io
import json
import os
import pwd
import struct
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from sandbox.commands import ui_dash
from sandbox.core import _paths, _remote
from sandbox.jobs import _trace_snapshot, panel_runs
from sandbox.jobs.models import JobSubmission, Lifecycle, SourceIdentity
from sandbox.jobs.output import JobOutputStore
from sandbox.jobs.registry import JobRepository
from sandbox.jobs.storage import JobStorage
from sandbox.remote_runtime import job_read
from sandbox.services.process import ProcessResult
from tests.subprocess_support import synthetic_environment


MARKER, IDENTITY = "b" * 24, "c" * 24
JOINED = {"joined": True, "provisioned": True, "ssh": "fixture@box.invalid",
          "control_url": "http://100.64.0.9:9174", "mcp_service": {"ownership_marker": MARKER},
          "control_identity": {"target_identity": IDENTITY}}


def ledger_files(path):
    return {file.name: file.read_bytes() for file in path.glob("registry.sqlite3*")}


class WebRunsTests(unittest.TestCase):
    def setUp(self):
        job_read._retry_at.clear()
        self.addCleanup(job_read._retry_at.clear)
        self.runtime = Path(self.enterContext(tempfile.TemporaryDirectory())) / "runtime"
        self.enterContext(patch.object(_paths, "RUNTIME_DIR", self.runtime))
        captured = []
        args = SimpleNamespace(port=8765, exact_port=True, host=None, allow_host=None, open=False)

        class CaptureServer:
            def __init__(self, _address, handler):
                captured.append(handler)

            def serve_forever(self):
                pass

        with patch("http.server.ThreadingHTTPServer", CaptureServer), contextlib.redirect_stdout(io.StringIO()):
            ui_dash.cmd_web({}, args)
        server = ThreadingHTTPServer(("127.0.0.1", 0), captured[0])
        self.port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .02}, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)

    def request(self, path, *, method="GET", headers=None):
        with contextlib.closing(http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)) as conn:
            conn.request(method, path, headers=headers or {})
            response = conn.getresponse()
            return response.status, response.getheader("Cache-Control"), json.loads(response.read())

    def test_durable_history_and_output_never_reconcile_a_queued_job(self):
        storage = JobStorage(self.runtime, free_disk_reserve=0)
        with contextlib.closing(JobRepository(storage.root / "registry.sqlite3")) as repository:
            first, _ = repository.accept(JobSubmission(
                "test", "/fixture/project", "fixture", "local", "older",
                ("echo", "unexposed-argv"), 30, SourceIdentity("fixture")))
            latest, _ = repository.accept(JobSubmission(
                "exec", "/fixture/project", "fixture", "local", "newer",
                ("echo", "unexposed-argv"), 30, SourceIdentity("fixture")))
            job_id = latest["job_id"]
            repository.transition(job_id, Lifecycle.QUEUED, queue_reason="capacity_busy", queue_position=2)
            storage.job_dir(job_id, create=True)
            writer = JobOutputStore(storage, repository, job_id)
            writer.append("stdout", b"old output\n" + b"x" * panel_runs.OUTPUT_BYTES + b"\n")
            writer.append("stderr", b'{"password":"fixture-hidden-value","message":"current diagnostic"}\n')
            writer.finish("stdout")
            writer.finish("stderr")
            before = repository.get(job_id)

            status, cache, page = self.request("/api/runs?limit=1")
            self.assertEqual((status, cache), (200, "no-store"))
            row, = page["jobs"]
            self.assertEqual((row["job_id"], row["host"], row["lifecycle_state"], row["queue_reason"],
                              row["queue_position"]), (job_id, "local", "queued", "capacity_busy", 2))
            self.assertIsNotNone(row["accepted_at"])
            self.assertIsNone(row["started_at"])
            self.assertEqual([r["job_id"] for r in self.request("/api/runs")[2]["jobs"]],
                             [job_id, first["job_id"]])
            status, cache, detail = self.request(f"/api/runs/{job_id}")
            self.assertEqual((status, cache, detail["job"]), (200, "no-store", row))
            self.assertTrue(detail["output"]["available"])
            self.assertTrue(detail["output"]["truncated"])
            rendered = detail["output"]["text"]
            self.assertIn("current diagnostic", rendered)
            self.assertIn("[REDACTED]", rendered)
            self.assertNotIn("old output", rendered)
            self.assertLessEqual(len(rendered.encode()), panel_runs.OUTPUT_BYTES)
            self.assertNotIn("fixture-hidden-value", json.dumps(detail))
            self.assertNotIn("unexposed-argv", json.dumps(detail))
            self.assertNotIn("/fixture/project", json.dumps(detail))
            self.assertEqual(repository.get(job_id), before)
            self.assertFalse((storage.job_dir(job_id) / "descriptor.json").exists())
            self.assertFalse((self.runtime / "workspaces").exists())

    def test_latest_page_does_not_write_live_wal_or_closed_ledger_sidecars(self):
        storage = JobStorage(self.runtime, free_disk_reserve=0)
        with contextlib.closing(JobRepository(storage.root / "registry.sqlite3")) as repository:
            for index in range(125):
                repository.accept(JobSubmission(
                    "exec", "/fixture/project", "fixture", "local", "fixture",
                    ("echo", "test"), 30, SourceIdentity("fixture"), request_id=f"run-{index}"))
            repository.connection.execute("UPDATE jobs SET accepted_at='2026-12-29T00:00:00+00:00'")
            expected = [row["job_id"] for row in repository.list(limit=100)]
            before = ledger_files(storage.root)
            self.assertIn("registry.sqlite3-wal", before)
            status, _, page = self.request("/api/runs?limit=100")
            self.assertEqual(status, 200)
            self.assertEqual([row["job_id"] for row in page["jobs"]], expected)
            self.assertEqual(ledger_files(storage.root), before)

        before = ledger_files(storage.root)
        self.assertEqual(before.get("registry.sqlite3-wal", b""), b"")
        self.assertEqual(self.request(f"/api/runs/{expected[0]}")[0], 200)
        self.assertEqual(ledger_files(storage.root), before)
        # Some SQLite builds retain the empty WAL and its checkpointed
        # index. Exercise a base with both sidecars absent on every build.
        for suffix in ("-wal", "-shm"):
            (storage.root / ("registry.sqlite3" + suffix)).unlink(missing_ok=True)
        self.assertEqual(self.request(f"/api/runs/{expected[0]}")[0], 200)
        self.assertEqual(ledger_files(storage.root), {"registry.sqlite3": before["registry.sqlite3"]})

    def test_truncated_wal_requires_a_fully_backfilled_index(self):
        storage = JobStorage(self.runtime, free_disk_reserve=0)
        ledger = storage.root / "registry.sqlite3"
        shm = Path(str(ledger) + "-shm")
        wal = Path(str(ledger) + "-wal")
        with contextlib.closing(JobRepository(ledger)) as repository:
            row, _ = repository.accept(JobSubmission(
                "test", "/fixture/project", "fixture", "local", "output",
                ("echo", "test"), 30, SourceIdentity("fixture")))
            busy, frames, backfilled = repository.connection.execute("PRAGMA wal_checkpoint(FULL)").fetchone()
            self.assertEqual((busy, backfilled), (0, frames))
            self.assertGreater(frames, 0)
            index = bytearray(shm.read_bytes())
        # Reproduce last-close truncation using a disposable, closed ledger.
        wal.write_bytes(b"")
        shm.write_bytes(index)
        before = ledger_files(storage.root)
        self.assertEqual(self.request("/api/runs")[2]["jobs"][0]["job_id"], row["job_id"])
        self.assertEqual(ledger_files(storage.root), before)
        struct.pack_into("=I", index, 96, frames - 1)
        shm.write_bytes(index)
        self.assertEqual(self.request("/api/runs")[0], 503)
        wal.unlink()
        self.assertEqual(self.request("/api/runs")[0], 503)

    def test_sidecar_cleanup_mid_snapshot_reports_unavailable(self):
        storage = JobStorage(self.runtime, free_disk_reserve=0)
        ledger = storage.root / "registry.sqlite3"
        sidecars = [ledger.with_name(ledger.name + suffix) for suffix in ("-wal", "-shm")]
        open_file = os.open

        for sidecar, detail in zip(sidecars, (False, True), strict=True):
            with self.subTest(sidecar=sidecar.name), contextlib.closing(JobRepository(ledger)) as repository:
                row, _ = repository.accept(JobSubmission(
                    "exec", "/fixture/project", "fixture", "local", "fixture",
                    ("echo", "test"), 30, SourceIdentity("fixture")))
                job_id = row["job_id"]
                checkpoint = repository.connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                self.assertEqual(tuple(checkpoint), (0, 0, 0))
                self.assertTrue(sidecar.exists())

                def open_after_cleanup(path, flags, *args, **kwargs):
                    if path == sidecar.name and kwargs.get("dir_fd") is not None:
                        repository.close()
                        for file in sidecars:
                            file.unlink(missing_ok=True)
                    return open_file(path, flags, *args, **kwargs)

                path = f"/api/runs/{job_id}" if detail else "/api/runs"
                with patch.object(_trace_snapshot.os, "open", open_after_cleanup):
                    status, cache, body = self.request(path)
                self.assertEqual((status, cache, body["code"]), (503, "no-store", "runs_unavailable"))

                status, cache, body = self.request(path)
                self.assertEqual((status, cache), (200, "no-store"))
                jobs = [body["job"]] if detail else body["jobs"]
                self.assertIn(job_id, [job["job_id"] for job in jobs])
                self.assertEqual(self.request("/api/runs/" + "e" * 32)[0], 404)
                self.assertEqual(set(ledger_files(storage.root)), {ledger.name})

    def test_fresh_ledger_stays_absent_and_access_and_queries_are_checked(self):
        self.assertEqual(self.request("/api/runs"), (200, "no-store", {"ok": True, "host": "local", "jobs": []}))
        self.assertEqual(self.request("/api/runs/" + "a" * 16)[:2], (404, "no-store"))

        with patch.object(_remote, "get_remote") as lookup:
            for path in ("/api/runs?limit=", "/api/runs?limit=101", "/api/runs?limit=1&limit=2",
                         "/api/runs?remote=-option", "/api/runs?remote=a&other=1",
                         "/api/runs?remote=a&remote=b", "/api/runs/short?remote=a",
                         "/api/runs/" + "a" * 16 + "?limit=1"):
                with self.subTest(path=path):
                    self.assertEqual(self.request(path)[:2], (400, "no-store"))
            self.assertEqual(self.request("/api/runs?remote=fixture",
                                         headers={"Origin": "https://untrusted.example.test"})[:2], (403, "no-store"))
            self.assertEqual(self.request("/api/runs?remote=fixture",
                                         headers={"Host": "rebinding.example.test"})[:2], (403, "no-store"))
            self.assertEqual(self.request("/api/runs?remote=fixture", method="POST")[0], 404)
            lookup.assert_not_called()
        self.assertFalse(self.runtime.exists())

    def test_local_server_alias_and_unknown_remote_never_check_ssh(self):
        with patch.object(ui_dash, "_hosts_control_service", return_value=True), \
                patch.object(_remote, "get_remote", return_value=None) as lookup, \
                patch.object(_remote, "ssh_run_bounded") as ssh:
            status, _, page = self.request("/api/runs?remote=this-server")
            self.assertEqual((status, page), (200, {"ok": True, "host": "this-server", "jobs": []}))
            lookup.assert_called_once_with("this-server", adopt_joined=False)
            self.assertEqual(self.request("/api/runs?remote=unknown")[0], 404)
            ssh.assert_not_called()

    def test_unavailable_output_keeps_run_visible_and_refuses_symlinked_stream(self):
        storage = JobStorage(self.runtime, free_disk_reserve=0)
        with contextlib.closing(JobRepository(storage.root / "registry.sqlite3")) as repository:
            row, _ = repository.accept(JobSubmission(
                "test", "/fixture/project", "fixture", "local", "output",
                ("echo", "test"), 30, SourceIdentity("fixture")))
        job_id = row["job_id"]
        directory = storage.job_dir(job_id, create=True) / "output"
        directory.mkdir(mode=0o700)
        unrelated = self.runtime / "unrelated"
        unrelated.write_bytes(b"outside output storage\n")
        (directory / "stdout.bin").symlink_to(unrelated)
        (directory / "combined.jsonl").write_text(json.dumps(
            {"stream": "stdout", "offset": 0, "size": 23}) + "\n")

        status, _, detail = self.request(f"/api/runs/{job_id}")
        self.assertEqual((status, detail["job"]["job_id"]), (200, job_id))
        self.assertEqual(detail["output"], {"available": False, "text": "", "truncated": False})

    def test_remote_detail_is_bounded_and_reprojected(self):
        job_id = "d" * 32
        remote = {"provisioned": True}
        frame = {"schema": 1, "status": 200, "body": {"ok": True, "host": "local", "job": {
            "job_id": job_id, "kind": "exec", "lifecycle_state": "failed", "health": "terminal",
            "exit_code": 3, "command_json": "unexposed-remote-argv", "host": "spoofed-host",
        }, "output": {"available": True, "truncated": False,
                      "text": "token=fixture-hidden-value\nremote diagnostic\n"}}}
        result = ProcessResult((), 0, json.dumps(frame).encode().hex(), "")
        with patch.object(_remote, "get_remote", return_value=remote) as lookup, \
                patch.object(_remote, "ssh_run_bounded", return_value=result) as ssh:
            status, cache, detail = self.request(f"/api/runs/{job_id}?remote=fixture")
        self.assertEqual((status, cache, detail["host"], detail["job"]["host"]),
                         (200, "no-store", "fixture", "fixture"))
        self.assertEqual(detail["job"]["exit_code"], 3)
        self.assertIn("remote diagnostic", detail["output"]["text"])
        self.assertNotIn("fixture-hidden-value", json.dumps(detail))
        self.assertNotIn("unexposed-remote-argv", json.dumps(detail))
        lookup.assert_called_once_with("fixture", adopt_joined=False)
        ssh.assert_called_once()
        entry, command = ssh.call_args.args
        self.assertIs(entry, remote)
        self.assertIn(f"-m sandbox.jobs.panel_runs 1 {job_id} ", command)
        self.assertEqual(ssh.call_args.kwargs, {"timeout": panel_runs.REMOTE_TIMEOUT,
                                                "max_output": panel_runs.WIRE_BYTES})

        frame["body"] = {"ok": True, "jobs": [frame["body"]["job"]]}
        page = ProcessResult((), 0, json.dumps(frame).encode().hex(), "")
        with patch.object(_remote, "get_remote", return_value=remote), \
                patch.object(_remote, "ssh_run_bounded", return_value=page):
            self.assertEqual(self.request("/api/runs?remote=fixture&limit=1"),
                             (200, "no-store", {"ok": True, "host": "fixture", "jobs": [detail["job"]]}))

    def test_joined_remote_uses_the_fixed_control_reader_without_ssh(self):
        home = self.runtime.parent / "sandbox"
        storage = JobStorage(home / "runtime", free_disk_reserve=0)
        (home / "sb-src").symlink_to(Path(__file__).resolve().parents[1], target_is_directory=True)
        with contextlib.closing(JobRepository(storage.root / "registry.sqlite3")) as repository:
            row, _ = repository.accept(JobSubmission(
                "exec", "/fixture/project", "fixture", "local", "fixture",
                ("echo", "test"), 30, SourceIdentity("fixture")))
            job_id = row["job_id"]
            repository.transition(job_id, Lifecycle.QUEUED, queue_reason="capacity_busy", queue_position=1)
        before = ledger_files(storage.root)
        account = SimpleNamespace(pw_dir=str(home.parent), pw_name="fixture")
        launch = asyncio.create_subprocess_exec

        async def launch_fixture(*argv, env, **options):
            return await launch(*argv, env=synthetic_environment(env), **options)

        def serve(_remote_record, path, *, timeout, payload):
            self.assertEqual((path, timeout), ("/job-read", job_read.REPLY_SECONDS))
            return asyncio.run(job_read.serve(payload, home=home, marker=MARKER, target_identity=IDENTITY))

        with patch.object(_remote, "get_remote", return_value=JOINED), \
                patch.object(_remote, "_remote_control_request", side_effect=serve) as control, \
                patch.object(_remote, "ssh_run_bounded", side_effect=AssertionError("unexpected SSH")), \
                patch.object(pwd, "getpwuid", return_value=account), \
                patch.object(asyncio, "create_subprocess_exec", side_effect=launch_fixture):
            status, cache, page = self.request("/api/runs?remote=fixture&limit=1")
            self.assertEqual((status, cache, page["host"]), (200, "no-store", "fixture"))
            job, = page["jobs"]
            self.assertEqual((job["job_id"], job["lifecycle_state"], job["queue_position"]),
                             (job_id, "queued", 1))
            self.assertEqual(self.request(f"/api/runs/{job_id}?remote=fixture")[2]["job"], job)
            missing = "e" * 32
            self.assertEqual(self.request(f"/api/runs/{missing}?remote=fixture")[0], 404)
        self.assertEqual([call.kwargs["payload"]["argv"] for call in control.call_args_list], [
            ["job-panel-runs", "1", "-", "1"],
            ["job-panel-runs", "1", job_id, "30"],
            ["job-panel-runs", "1", missing, "30"],
        ])
        self.assertEqual(ledger_files(storage.root), before)
        self.assertFalse(storage.job_dir(job_id).exists())

    def test_joined_remote_falls_back_when_control_cannot_serve_runs(self):
        body = {"ok": True, "host": "local", "jobs": []}
        frame = json.dumps({"schema": 1, "status": 200, "body": body}).encode().hex()
        result = ProcessResult((), 0, frame, "")
        control = {"job_read_schema": 1, "account": "fixture", "ownership_marker": MARKER,
                   "target_identity": IDENTITY, "returncode": 0, "output": job_read.pack(frame, "")}
        for reply in (RuntimeError("remote control returned HTTP 400"),
                      {**control, "target_identity": "d" * 24},
                      {**control, "output": job_read.pack("bad frame", "")},
                      {**control, "output": job_read.pack("0" * (panel_runs.WIRE_BYTES + 1), "")}):
            with self.subTest(reply_type=type(reply)), \
                    patch.object(_remote, "get_remote", return_value=JOINED), \
                    patch.object(_remote, "_remote_control_request", side_effect=[reply]) as request, \
                    patch.object(_remote, "ssh_run_bounded", return_value=result) as ssh:
                job_read._retry_at.clear()
                self.assertEqual(self.request("/api/runs?remote=fixture"),
                                 (200, "no-store", {**body, "host": "fixture"}))
                request.assert_called_once()
                ssh.assert_called_once()
                self.assertIn("-m sandbox.jobs.panel_runs 1 - 30", ssh.call_args.args[1])

    def test_remote_version_and_transport_failures_keep_diagnostics_private(self):
        unsupported_schema = json.dumps({"schema": 2}).encode().hex()
        for result, code in (
            (ProcessResult((), 66, "", "private-stderr"), "remote_runs_unsupported"),
            (ProcessResult((), 0, unsupported_schema, ""), "remote_runs_unsupported"),
            (ProcessResult((), 0, "bad", "private-stderr"), "runs_unavailable"),
            (ProcessResult((), 0, "", "private-stderr", stdout_truncated=True), "runs_unavailable"),
        ):
            with self.subTest(code=code), patch.object(_remote, "get_remote", return_value={"provisioned": True}), \
                    patch.object(_remote, "ssh_run_bounded", return_value=result) as ssh:
                status, cache, body = self.request("/api/runs?remote=fixture")
                self.assertEqual((status, cache, body["code"]), (503, "no-store", code))
                self.assertNotIn("private-stderr", json.dumps(body))
                ssh.assert_called_once()
