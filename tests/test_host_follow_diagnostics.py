"""Failure evidence shown by the direct follow-status path."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from sandbox.application.server_cli import nested_request_id
from sandbox.commands import host_follow
from sandbox.hosting.follow.apply import apply_request_id
from sandbox.hosting.follow.store import FollowStore, empty_state
from sandbox.jobs.models import JobSubmission, SourceIdentity
from sandbox.jobs.output import JobOutputStore
from sandbox.jobs.registry import JobRepository
from sandbox.jobs.storage import JobStorage


class FollowFailureStatusTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = FollowStore(self.home / "runtime" / "hosting" / "follow")
        self.storage = JobStorage(self.home / "runtime", free_disk_reserve=0)
        self.repository = JobRepository(self.storage.root / "registry.sqlite3")
        self.addCleanup(self.repository.close)
        self.enterContext(patch.object(host_follow.units, "installed", return_value=True))
        self.enterContext(patch("sandbox.application.context.durable_job_dependencies",
                                side_effect=AssertionError("status cannot initialize job execution")))

    def job(self, request, *, parent=None, log=None, digest=None, lifecycle="failed"):
        row, _ = self.repository.accept(JobSubmission(
            "exec", str(self.home), "fixture", "local", "fixture", ("true",), 60,
            SourceIdentity("commit"), request_id=request, parent_job_id=parent))
        job_id = row["job_id"]
        if log or digest:
            self.storage.job_dir(job_id, create=True)
            output = JobOutputStore(self.storage, self.repository, job_id)
            output.append("stderr", (log or "prepare finished").encode())
        if digest:
            self.storage.write_json_atomic(job_id, "output/digest.json", digest)
        self.repository.transition(job_id, lifecycle, exit_code=1 if lifecycle == "failed" else None)
        return job_id

    def write_attempt(self, attempt, **fields):
        state = {**empty_state(), "attempt": attempt, **fields}
        self.store.write({"name": "preview", "remote": "original", "repos": [], "ref": "main",
                          "template": "stack.yml", "owner": "fixture", "state": state})

    def status(self, remote=None):
        payload = host_follow.status_here(SimpleNamespace(name="preview", remote=remote),
                                          SimpleNamespace(sandbox_home=self.home))
        self.assertTrue(payload["ok"], payload)
        return payload

    def test_legacy_prepare_failure_uses_retained_digest_before_the_tail(self):
        request = "follow-preview-" + "a" * 16
        job = self.job(request, log="zip build failed", digest=(
            "src/panel.ts(5,3): error TS2307: Cannot find module '@demo/components/hitRatio'\n"
            "Authorization: Bearer synthetic_test_value_abcdefghijklmnopqrstuvwxyz"))
        self.write_attempt({"id": "a" * 16, "job_id": job, "request_id": request, "status": "failed",
                            "reason": "follow_prepare_failed: prepare exited 1"},
                           failed_heads={"source": "a" * 40})
        payload = self.status()
        row = payload["follows"][0]
        failure = row["failure"]
        self.assertEqual((failure["phase"], failure["code"], failure["job_id"]),
                         ("prepare", "follow_prepare_typescript_failed", job))
        self.assertEqual(failure["log_evidence"], "available")
        self.assertIn("TS2307", host_follow._render(payload))
        self.assertNotIn("synthetic_test_value_abcdefghijklmnopqrstuvwxyz", json.dumps(payload))
        self.assertEqual(row["failed_heads"], {"source": "a" * 40})

    def test_apply_failure_checks_child_lineage_and_addresses_the_selected_remote(self):
        attempt_id = "b" * 16
        request = f"follow-preview-{attempt_id}"
        parent = self.job(request)
        delivery_request = nested_request_id(parent, apply_request_id("preview", attempt_id))
        child = self.job(delivery_request, parent=parent, log=(
            "error: hosting_delivery_failed: blue_green_side_unhealthy: remote healthcheck did not return "
            "200-200 within 60 seconds\n"))
        attempt = {"id": attempt_id, "job_id": parent, "request_id": request, "status": "failed",
                   "apply_job_id": child, "reason": "stack_apply_failed: exit 1"}
        self.write_attempt(attempt)
        failure = self.status("selected")["follows"][0]["failure"]
        self.assertEqual((failure["code"], failure["job_lifecycle"], failure["job_exit_code"]),
                         ("blue_green_side_unhealthy", "failed", 1))
        self.assertEqual(failure["delivery_request_id"], delivery_request)
        self.assertEqual(failure["next_cmd"], "sb delivery inspect --server-owned --remote selected "
                         f"--original-job-id {child} --request-id {delivery_request} --json")
        mismatch = self.job("different-request", parent=parent, log="An unrelated job's output\n")
        self.write_attempt({**attempt, "apply_job_id": mismatch})
        missing = self.status("selected")["follows"][0]["failure"]
        self.assertIsNone(missing["delivery_request_id"])
        self.assertIsNone(missing["log_excerpt"])
        self.assertEqual(missing["log_evidence"], "unavailable")

    def test_unknown_apply_points_to_the_original_job_status(self):
        attempt_id = "c" * 16
        request = f"follow-preview-{attempt_id}"
        parent = self.job(request)
        delivery_request = nested_request_id(parent, apply_request_id("preview", attempt_id))
        child = self.job(delivery_request, parent=parent, lifecycle="running")
        self.write_attempt({"id": attempt_id, "job_id": parent, "request_id": request, "status": "unknown",
                            "apply_job_id": child, "reason": "follow_apply_wait_deadline"})
        failure = self.status()["follows"][0]["failure"]
        self.assertEqual((failure["code"], failure["job_lifecycle"], failure["log_evidence"]),
                         ("follow_apply_wait_deadline", "running", "unavailable"))
        self.assertEqual(failure["next_cmd"], f"sb job-status {child} --local --json")
