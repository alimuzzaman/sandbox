"""Job retention and legacy workspace pruning at the end of a routine run.

The scheduled cleanup routine ends each run (spec 057 and spec 090 alike)
with a bounded ``retention_sweep`` and a bounded prune of stale, unreferenced
``runtime/jobs/workspaces/<namespace>/<label>`` metadata leaves. Neither part
may fail or change the run's outcome.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch

from sandbox.jobs.registry import JobRepository
from sandbox.resources.cleanup_routine import run as routine_run
from sandbox.resources.cleanup_routine.store import RoutineStore
from sandbox.workspaces.repository import WorkspaceRepository

DAY = 86400
REV = "c" * 24


class FakeJobService:
    """``retention_sweep`` over a backlog of ``backlog`` expired jobs."""

    def __init__(self, backlog=0, error=None):
        self.backlog = backlog
        self.error = error
        self.calls = []

    def retention_sweep(self, *, retention_days, limit, **kwargs):
        self.calls.append({"retention_days": retention_days, "limit": limit, **kwargs})
        if self.error is not None:
            raise self.error
        take = min(limit, self.backlog)
        self.backlog -= take
        cleaned = [{"job_id": f"job-{index}", "ok": True, "removed": ["logs"]}
                   for index in range(take)]
        return {"ok": True, "cleaned": cleaned, "truncated": self.backlog > 0,
                "retention_days": retention_days, "limit": limit}


class EmptyPlan:
    """Reclaim service with nothing to remove: the run ends nothing_to_do."""

    def plan(self, tier, **kwargs):
        return {"ok": True, "data": {"plan_id": "p", "candidates": [], "skipped": [],
                                     "deployment_inventory_complete": True,
                                     "engine_complete": True}}


def _insert(connection, table, values):
    """Insert one row, filling every other NOT NULL column with a neutral value."""
    row = dict(values)
    for _cid, name, kind, notnull, default, primary in connection.execute(
            f"PRAGMA table_info({table})"):
        if name in row or not notnull or default is not None:
            continue
        row[name] = 1 if "INT" in (kind or "").upper() else f"{name}-{len(row)}"
    names = ",".join(row)
    connection.execute(f"INSERT INTO {table} ({names}) VALUES ({','.join('?' * len(row))})",
                       tuple(row.values()))


class HostCase(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        self.runtime = self.home / "runtime"
        self.jobs = self.runtime / "jobs"
        self.legacy = self.jobs / "workspaces"
        self.legacy.mkdir(parents=True)
        self.registry_path = self.jobs / "registry.sqlite3"
        JobRepository(self.registry_path).close()
        self.old = time.time() - 10 * DAY
        self.now = datetime.now(timezone.utc)

    def iso(self, days_ago):
        return (self.now - timedelta(days=days_ago)).isoformat().replace("+00:00", "Z")

    def job(self, job_id, label, lifecycle="succeeded", finished_days_ago=20,
            cleanup_state="completed"):
        connection = sqlite3.connect(self.registry_path)
        try:
            _insert(connection, "jobs", {
                "job_id": job_id, "workspace_label": label, "lifecycle": lifecycle,
                "finished_at": None if finished_days_ago is None else self.iso(finished_days_ago),
                "accepted_at": self.iso(30), "cleanup_state": cleanup_state,
            })
            connection.commit()
        finally:
            connection.close()

    def leaf(self, namespace, label, *, age=None, extra=False):
        mtime = self.old if age is None else time.time() - age
        directory = self.legacy / namespace / label
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "workspace.json").write_text(json.dumps({"label": label}))
        if extra:
            (directory / "checkout.txt").write_text("x")
            os.utime(directory / "checkout.txt", (mtime, mtime))
        for item in (directory / "workspace.json", directory, directory.parent):
            os.utime(item, (mtime, mtime))
        return directory

    def index(self, namespace, label):
        index_path = self.runtime / "workspaces" / "index.sqlite3"
        WorkspaceRepository(index_path, self.legacy)
        connection = sqlite3.connect(index_path)
        try:
            _insert(connection, "workspaces", {
                "workspace_id": "ws_" + "a" * 32, "label": label, "namespace": namespace,
                "path": str(self.legacy / namespace / label / "workspace.json"),
                "created_at": self.iso(30), "updated_at": self.iso(30),
            })
            connection.commit()
        finally:
            connection.close()

    def prune(self):
        cutoff = self.now - timedelta(days=routine_run.JOB_RETENTION_DAYS)
        return routine_run._prune_legacy_workspaces(
            self.runtime, cutoff=cutoff.timestamp(),
            cutoff_iso=cutoff.isoformat().replace("+00:00", "Z"),
            deadline=time.monotonic() + 30, monotonic=time.monotonic)


class LegacyWorkspacePruning(HostCase):
    def test_stale_unreferenced_leaf_and_its_namespace_are_removed(self):
        self.leaf("local-abc", "ci-1")
        self.job("j1", "ci-1")  # terminal, old, cleaned up
        summary = self.prune()
        self.assertEqual(summary["status"], "complete")
        self.assertEqual(summary["removed"], 1)
        self.assertEqual(summary["removed_namespaces"], 1)
        self.assertFalse((self.legacy / "local-abc").exists())

    def test_leaf_used_by_an_active_queued_or_recent_job_is_kept(self):
        self.leaf("local-a", "running-label")
        self.leaf("local-b", "queued-label")
        self.leaf("local-c", "recent-label")
        self.leaf("local-d", "pending-cleanup")
        self.job("j1", "running-label", lifecycle="running", finished_days_ago=None)
        self.job("j2", "queued-label", lifecycle="queued", finished_days_ago=None)
        self.job("j3", "recent-label", finished_days_ago=1)
        self.job("j4", "pending-cleanup", cleanup_state="retained")
        summary = self.prune()
        self.assertEqual(summary["removed"], 0)
        self.assertEqual(summary["kept"], {"job_reference": 4})
        for namespace, label in (("local-a", "running-label"), ("local-b", "queued-label"),
                                 ("local-c", "recent-label"), ("local-d", "pending-cleanup")):
            self.assertTrue((self.legacy / namespace / label / "workspace.json").is_file())

    def test_indexed_recent_and_non_metadata_leaves_are_kept(self):
        self.leaf("local-idx", "default")
        self.index("local:idx", "default")
        self.leaf("local-new", "fresh", age=60)
        self.leaf("local-extra", "busy", extra=True)
        summary = self.prune()
        self.assertEqual(summary["removed"], 0)
        self.assertEqual(summary["kept"], {"indexed": 1, "recent": 1, "not_metadata_leaf": 1})
        self.assertTrue((self.legacy / "local-idx" / "default" / "workspace.json").exists())
        self.assertTrue((self.legacy / "local-new" / "fresh" / "workspace.json").exists())
        self.assertTrue((self.legacy / "local-extra" / "busy" / "checkout.txt").exists())

    def test_symlinked_namespace_is_never_followed(self):
        outside = self.home / "outside" / "victim"
        outside.mkdir(parents=True)
        (outside / "workspace.json").write_text("{}")
        os.symlink(self.home / "outside", self.legacy / "local-link")
        summary = self.prune()
        self.assertEqual(summary["removed"], 0)
        self.assertEqual(summary["kept"], {"unmanaged_entry": 1})
        self.assertTrue((outside / "workspace.json").exists())

    def test_unreadable_registry_keeps_every_leaf(self):
        self.leaf("local-abc", "ci-1")
        self.registry_path.unlink()
        self.registry_path.write_bytes(b"not a sqlite database" * 64)
        summary = self.prune()
        self.assertEqual(summary["status"], "evidence_unavailable")
        self.assertEqual(summary["removed"], 0)
        self.assertTrue((self.legacy / "local-abc" / "ci-1" / "workspace.json").exists())

    def test_missing_registry_keeps_every_leaf(self):
        self.leaf("local-abc", "ci-1")
        self.registry_path.unlink()
        summary = self.prune()
        self.assertEqual(summary["status"], "evidence_unavailable")
        self.assertTrue((self.legacy / "local-abc" / "ci-1").exists())

    def test_batch_limit_bounds_removals_and_reports_truncated(self):
        for index in range(5):
            self.leaf("local-many", f"ci-{index}")
        with patch.object(routine_run, "LEGACY_WORKSPACE_LIMIT", 2):
            summary = self.prune()
            self.assertEqual(summary["removed"], 2)
            self.assertTrue(summary["truncated"])
            self.assertEqual(len(list((self.legacy / "local-many").iterdir())), 3)
        summary = self.prune()  # the next run carries on
        self.assertEqual(summary["removed"], 3)
        self.assertFalse(summary["truncated"])
        # The first run's removals made the namespace recent: it waits for the
        # cutoff like a freshly created one, then goes.
        self.assertEqual(summary["removed_namespaces"], 0)
        os.utime(self.legacy / "local-many", (self.old, self.old))
        self.assertEqual(self.prune()["removed_namespaces"], 1)
        self.assertFalse((self.legacy / "local-many").exists())


class RoutineRunRetention(HostCase):
    def setUp(self):
        super().setUp()
        self.store = RoutineStore(self.runtime / "resources" / "cleanup-routine")
        self.store.write_config({
            "schema": 1, "enabled": True, "cadence": "daily", "timeout": "30min",
            "randomized_delay": "5min", "exclusions": [], "enabled_revision": REV,
            "enabled_at": "2026-10-01T00:00:00Z", "disabled_at": None,
            "unit": "sandbox-cleanup-routine",
        })
        for target, value in (("_hosted_pass", {"ok": True, "outcomes": []}),
                              ("apply_transaction_active", False)):
            patcher = patch.object(routine_run, target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_once(self, service=None, host_config=None, factory=None):
        return routine_run.run_routine(
            runtime=self.runtime, store=self.store, service_factory=EmptyPlan,
            host_config={} if host_config is None else host_config, revision=REV,
            job_service_factory=factory or (lambda: service))

    def test_scheduled_run_sweeps_jobs_and_prunes_legacy_leaves(self):
        self.leaf("local-abc", "ci-1")
        service = FakeJobService(backlog=150)
        payload = self.run_once(service)
        self.assertTrue(payload["ok"], payload)
        record = payload["run"]
        self.assertEqual(record["outcome"], "nothing_to_do")
        block = record["job_retention"]
        self.assertEqual(block["ok"], True)
        self.assertEqual(block["cleaned_jobs"], 150)
        self.assertEqual(block["cleaned_legacy_workspaces"], 1)
        self.assertEqual(block["retention_days"], routine_run.JOB_RETENTION_DAYS)
        self.assertFalse(block["truncated"])
        self.assertTrue(service.calls)
        self.assertTrue(all(call["retention_days"] == 7 and call["limit"] <= 200
                            for call in service.calls))
        stored = self.store.runs()[0]
        self.assertEqual(stored["job_retention"]["cleaned_jobs"], 150)

    def test_keep_set_runs_end_with_retention_too(self):
        service = FakeJobService(backlog=3)
        payload = self.run_once(service, host_config={
            "resources": {"cleanup_policy": {"mode": "bogus"}}})
        record = payload["run"]
        self.assertEqual((record["outcome"], record["reason"]),
                         ("refused", "cleanup_policy_invalid"))
        self.assertEqual(record["job_retention"]["cleaned_jobs"], 3)

    def test_job_batch_limit_bounds_work_and_sets_truncated(self):
        service = FakeJobService(backlog=1000)
        with patch.object(routine_run, "JOB_RETENTION_LIMIT", 300):
            block = self.run_once(service)["run"]["job_retention"]
        self.assertEqual(block["cleaned_jobs"], 300)
        self.assertTrue(block["jobs_truncated"])
        self.assertTrue(block["truncated"])
        self.assertEqual(service.backlog, 700)

    def test_sweep_error_is_isolated_from_the_run(self):
        self.leaf("local-abc", "ci-1")
        payload = self.run_once(FakeJobService(error=RuntimeError("boom /secret/path")))
        self.assertTrue(payload["ok"], payload)
        record = payload["run"]
        self.assertEqual(record["outcome"], "nothing_to_do")
        block = record["job_retention"]
        self.assertFalse(block["ok"])
        self.assertEqual(block["error"], "RuntimeError")
        self.assertEqual(block["jobs_status"], "failed")
        # The legacy part still ran.
        self.assertEqual(block["cleaned_legacy_workspaces"], 1)

    def test_service_factory_and_legacy_errors_are_isolated(self):
        def broken():
            raise OSError("no registry")

        with patch.object(routine_run, "_prune_legacy_workspaces", side_effect=ValueError("x")):
            payload = self.run_once(factory=broken)
        self.assertTrue(payload["ok"], payload)
        block = payload["run"]["job_retention"]
        self.assertFalse(block["ok"])
        self.assertEqual(block["error"], "OSError")
        self.assertEqual((block["jobs_status"], block["legacy_status"]), ("failed", "failed"))

    def test_busy_run_skips_retention(self):
        service = FakeJobService(backlog=5)
        with patch.object(routine_run, "apply_transaction_active", return_value=True):
            payload = self.run_once(service)
        self.assertEqual(payload["run"]["outcome"], "skipped_busy")
        self.assertNotIn("job_retention", payload["run"])
        self.assertEqual(service.calls, [])

    def test_default_service_is_skipped_for_a_non_host_runtime(self):
        payload = routine_run.run_routine(
            runtime=self.runtime, store=self.store, service_factory=EmptyPlan,
            host_config={}, revision=REV)
        block = payload["run"]["job_retention"]
        self.assertEqual(block["jobs_status"], "skipped_foreign_runtime")
        self.assertTrue(block["ok"])


if __name__ == "__main__":
    unittest.main()
