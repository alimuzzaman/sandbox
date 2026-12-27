import os
import io
import json
import subprocess
from contextlib import redirect_stdout
from types import SimpleNamespace
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from sandbox.application.job_service import JobService
from sandbox.jobs.metrics import append, read, sample
from sandbox.jobs.models import JobSubmission, SourceIdentity
from sandbox.jobs.registry import JobRepository
from sandbox.jobs.storage import JobStorage


class MetricsTests(unittest.TestCase):
    def test_proc_and_portable_fallback_metrics_expose_movement_evidence(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp); (root / "42").mkdir()
            (root / "42" / "stat").write_text("42 (worker) S " + "0 " * 11 + "10 20 0\n")
            (root / "42" / "status").write_text("VmRSS:\t12 kB\n")
            (root / "42" / "io").write_text("read_bytes: 5\nwrite_bytes: 7\n")
            value = sample(42, proc_root=root, disk_path=root)
            self.assertEqual(value["rss_bytes"], 12 * 1024)
            self.assertEqual((value["io_read_bytes"], value["io_write_bytes"]), (5, 7))
            self.assertIn("proc_stat", value["capabilities"])
            self.assertIn("disk_free", value["capabilities"])
            self.assertEqual(len(value["movement_digest"]), 64)

    def test_portable_ps_fallback_keeps_sampling_best_effort(self):
        with tempfile.TemporaryDirectory() as temp, \
                patch("sandbox.jobs.metrics.subprocess.run", return_value=SimpleNamespace(
                    returncode=0, stdout="9 S\n")):
            value = sample(42, proc_root=Path(temp), disk_path=temp)
        self.assertEqual((value["rss_bytes"], value["state"]), (9 * 1024, "S"))
        self.assertIn("portable_ps", value["capabilities"])
    def test_metrics_are_best_effort_and_durably_indexed(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = JobRepository(Path(temp) / "jobs.sqlite")
            job, _ = repo.accept(JobSubmission("test", "/p", "p", "local", "w", ("echo", "x"), 60, SourceIdentity("s")))
            storage = JobStorage(temp, free_disk_reserve=0); storage.job_dir(job["job_id"], create=True)
            value = append(storage, repo, job["job_id"], sample(os.getpid()))
            self.assertEqual(len(read(storage, job["job_id"])), 1)
            self.assertIn("timestamp", value)
            self.assertEqual(repo.snapshot(job["job_id"])["metrics"]["samples"], 1)
            repo.close()

    def test_available_missing_expired_and_unknown_metrics(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = JobRepository(Path(temp) / "jobs.sqlite")
            storage = JobStorage(temp, free_disk_reserve=0)
            service = JobService(repo, storage, None, launcher=lambda _: None)
            job, _ = repo.accept(JobSubmission("test", temp, "p", "local", "w",
                ("echo", "x"), 60, SourceIdentity("s")))
            job_id = job["job_id"]
            pending = service.read_metrics(job_id)
            self.assertEqual((pending["reason"], pending["retryable"]), ("pending", True))
            self.assertEqual(service.read_metrics("a" * 32)["code"], "job_not_found")
            repo.transition(job_id, "running")
            self.assertTrue(service.read_metrics(job_id)["retryable"])
            storage.job_dir(job_id, create=True)
            recorded = {"timestamp": 1.0, "cpu_seconds": 0.1}
            append(storage, repo, job_id, recorded)
            self.assertEqual(service.read_metrics(job_id, limit=1)["samples"], [recorded])
            repo.transition(job_id, "succeeded", exit_code=0)
            with patch("sandbox.jobs.metrics.read", return_value=[]):
                missing = service.read_metrics(job_id)
                self.assertEqual((missing["reason"], missing["retryable"]), ("missing", False))
            metrics_file = storage.job_dir(job_id) / "metrics.jsonl"
            self.assertTrue(metrics_file.exists())
            service.cleanup(job_id, logs=False, artifacts=False, metrics=True)
            self.assertFalse(metrics_file.exists())
            result = service.read_metrics(job_id)
            self.assertEqual((result["ok"], result["code"], result["reason"], result["samples"]),
                             (False, "metrics_unavailable", "expired", []))
            repo.close()

    def test_remote_cli_keeps_controller_metrics_outcomes_distinct_from_lost_transport(self):
        from sandbox.commands.jobs_runtime import cmd_job_metrics
        from sandbox.jobs.metrics import job_not_found, unavailable
        from sandbox.transports.remote_jobs import RemoteJobTransport

        job_id = "a" * 32
        args = SimpleNamespace(job_id=job_id, limit=1, json=True, remote="fixture")
        sample = {"timestamp": 1.0}
        available = {"ok": True, "job_id": job_id, "samples": [sample]}
        cases = (
            (0, available, None, None),
            (1, unavailable(job_id, "pending"), "metrics_unavailable", "pending"),
            (1, unavailable(job_id, "missing"), "metrics_unavailable", "missing"),
            (1, unavailable(job_id, "expired"), "metrics_unavailable", "expired"),
            (1, job_not_found(job_id), "job_not_found", None),
            (0, available | {"samples": []}, "metrics_unavailable", "pending"),
            (1, unavailable("b" * 32, "expired"), "remote_job_transport_error", None),
            (255, None, "remote_job_transport_error", None),
        )
        for controller_exit, payload, code, reason in cases:
            with self.subTest(controller_exit=controller_exit, payload=payload):
                output = io.StringIO()
                reply = subprocess.CompletedProcess([], controller_exit,
                    json.dumps(payload) if payload is not None else "", "")
                with patch("sandbox.core._remote.get_remote", return_value={"provisioned": True}), \
                        patch.object(RemoteJobTransport, "_read", return_value=reply), redirect_stdout(output):
                    if code is None:
                        cmd_job_metrics(None, args)
                    else:
                        with self.assertRaises(SystemExit) as stopped:
                            cmd_job_metrics(None, args)
                        self.assertEqual(stopped.exception.code, 1)
                result = json.loads(output.getvalue())
                self.assertEqual((result.get("code"), result.get("reason")), (code, reason))
                if reason == "pending":
                    self.assertTrue(result["retryable"])
                if code is None:
                    self.assertEqual(result["samples"], [sample])
