"""The server's workspace record of a command that ran without a source ends with its job."""
from __future__ import annotations

import sqlite3
import tempfile
import threading
import unittest
import unittest.mock
from dataclasses import replace
from pathlib import Path

from sandbox.application.job_service import JobService
from sandbox.application.workspace_service import WorkspaceService
from sandbox.jobs.models import JobSubmission, Lifecycle, SourceIdentity
from sandbox.jobs.registry import JobRepository
from sandbox.jobs.storage import JobStorage
from sandbox.workspaces.repository import WorkspaceIndexError, WorkspaceRepository

LABEL = "server-cli-" + "a" * 24


class RequestWorkspaceCleanupTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        runtime = self.home / "runtime"
        self.here = runtime / "hosting" / "here"
        (self.here / "src").mkdir(parents=True)
        storage = JobStorage(runtime)
        self.jobs = JobRepository(storage.root / "registry.sqlite3")
        self.addCleanup(self.jobs.close)
        self.index = WorkspaceRepository(runtime / "workspaces" / "index.sqlite3", storage.root / "workspaces")
        self.workspaces = WorkspaceService(target_service=None, repository=self.index)
        self.service = JobService(self.jobs, storage, None, workspace_registry=self.workspaces)
        self.before = self.traces()

    def job(self, request, *, label=LABEL, root=None, kind="server-cli", finished=True, retry_of=None):
        """An accepted job with its workspace record, as ``JobService.submit`` makes them."""
        submission = JobSubmission(
            kind=kind, project_root=str(root or self.here), project_identity="p" * 8, target_kind="local",
            remote_name=None, workspace_label=label, argv=("true",), deadline_seconds=60,
            source=SourceIdentity("s"), request_id=request, retry_of_job_id=retry_of)
        with self.workspaces.submission_guard(submission):
            record = self.workspaces.ensure_submission(submission)
            row, _ = self.jobs.accept(submission, workspace_id=record.workspace_id)
        self.service.storage.job_dir(row["job_id"], create=True)
        self.jobs.transition(row["job_id"], Lifecycle.RUNNING)
        if finished:
            self.finish(row["job_id"])
        return row["job_id"], record

    def finish(self, job_id):
        self.jobs.transition(job_id, Lifecycle.SUCCEEDED, exit_code=0)

    def traces(self):
        """Everything one command leaves: rows of each table, files."""
        connection = sqlite3.connect(self.index.index_path)
        try:
            rows = {table: connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                    for table in ("workspaces", "workspace_aliases", "workspace_audit")}
        finally:
            connection.close()
        return {**rows, "locks": len(list(self.index.index_path.parent.glob(".operation-*.lock"))),
                "folders": len(list(self.index.legacy_root.glob("*/*")))}

    def test_the_sweep_that_prunes_the_job_removes_every_trace(self):
        self.job("one")
        self.assertEqual([self.traces()[key] - self.before[key] for key in self.before], [1] * 5)
        # Not old enough yet.
        self.service.retention_sweep(retention_days=7)
        self.assertEqual(self.traces()["workspaces"], 1)
        swept = self.service.retention_sweep(retention_days=0)
        self.assertEqual((swept["ok"], swept["cleaned"][0]["removed"]), (True, ["workspace_record"]))
        self.assertEqual(self.traces(), self.before)
        self.assertTrue((self.here / "src").is_dir())
        self.assertEqual(self.service.retention_sweep(retention_days=0)["cleaned"], [])

    def test_an_active_job_keeps_its_record(self):
        job_id, record = self.job("one", finished=False)
        self.service.retention_sweep(retention_days=0)
        with self.assertRaisesRegex(RuntimeError, "active_job_protected"):
            self.service.cleanup(job_id)
        self.assertIsNotNone(self.index.get(record.workspace_id))

    def test_a_running_retry_keeps_the_record_until_it_is_pruned_itself(self):
        first, record = self.job("one")
        retry, same = self.job("two", finished=False, retry_of=first)
        self.assertEqual(same.workspace_id, record.workspace_id)
        self.assertTrue(self.service.cleanup(first)["ok"])
        self.assertIsNotNone(self.index.get(record.workspace_id))
        self.finish(retry)
        self.service.retention_sweep(retention_days=0)
        self.assertEqual(self.traces(), self.before)

    def test_other_workspaces_are_kept(self):
        project = self.home / "project"
        project.mkdir()
        inside = self.here / "src" / "tree"
        inside.mkdir()
        for name, fields in (
                ("a checkout's shared label", {"label": "server-cli", "root": project}),
                ("a job of --here", {"label": "default"}),
                ("a checkout with such a label", {"root": project}),
                ("a snapshot under here", {"label": "server-cli-" + "b" * 24, "root": inside}),
                ("another kind", {"label": "server-cli-" + "c" * 24, "kind": "exec"})):
            with self.subTest(name):
                job_id, record = self.job(name.replace(" ", "-").replace("'", ""), **fields)
                self.assertNotIn("workspace_record", self.service.cleanup(job_id)["removed"])
                self.assertIsNotNone(self.index.get(record.workspace_id))
                self.assertTrue(Path(record.path).is_file())

    def test_the_record_of_a_no_source_job_ends_with_it_but_its_folder_stays(self):
        from sandbox.application.server_cli import no_source_job_dir, no_source_job_label
        folder = self.home / no_source_job_dir("p" * 8)
        folder.mkdir(parents=True)
        (folder / "report.txt").write_text("kept")
        label = no_source_job_label("one")
        self.job("one", kind="exec", label=label, root=folder)
        self.assertEqual(self.service.retention_sweep(retention_days=0)["cleaned"][0]["removed"],
                         ["workspace_record"])
        self.assertEqual(self.traces(), self.before)
        self.assertEqual((folder / "report.txt").read_text(), "kept")
        first, record = self.job("again", kind="exec", label=label, root=folder)
        retry, _same = self.job("retry", kind="exec", label=label, root=folder, finished=False, retry_of=first)
        self.service.cleanup(first)
        self.assertIsNotNone(self.index.get(record.workspace_id))  # The retry still runs with it.
        self.finish(retry)
        self.service.retention_sweep(retention_days=0)
        self.assertEqual(self.traces(), self.before)
        other = self.home / no_source_job_dir("another project")
        other.mkdir()
        for name, fields in (("two", {"kind": "test", "root": folder}), ("three", {"root": other}),
                             ("four", {"root": self.here})):
            with self.subTest(name):
                job_id, record = self.job(name, **{"kind": "exec", "label": no_source_job_label(name), **fields})
                self.assertNotIn("workspace_record", self.service.cleanup(job_id)["removed"])
                self.assertIsNotNone(self.index.get(record.workspace_id))

    def test_a_credential_like_command_is_refused_before_a_workspace_exists(self):
        from sandbox.services.redaction import CredentialLikeArgv
        submission = JobSubmission(
            kind="exec", project_root=str(self.here), project_identity="p" * 8, target_kind="local",
            remote_name=None, workspace_label="default", argv=("run", "--password", "synthetic-fixture"),
            deadline_seconds=60, source=SourceIdentity("s"), request_id="one")
        with self.assertRaises(CredentialLikeArgv) as caught:
            self.service.submit(submission)
        self.assertNotIn("synthetic-fixture", str(caught.exception))
        self.assertEqual(self.traces(), self.before)

    def test_a_local_matrix_with_a_credential_like_command_records_nothing(self):
        from sandbox.services.redaction import CredentialLikeArgv
        safe = JobSubmission(
            kind="exec", project_root=str(self.here), project_identity="p" * 8, target_kind="local",
            remote_name=None, workspace_label="a", argv=("true",), deadline_seconds=60,
            source=SourceIdentity("s"), workspace_mode="isolated")
        unsafe = replace(safe, workspace_label="b", argv=("run", "--password", "synthetic-fixture"))
        with self.assertRaises(CredentialLikeArgv):
            self.service.submit_matrix([safe, unsafe])
        self.assertEqual(self.jobs.connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 0)
        self.assertEqual(self.traces(), self.before)

    def test_a_folder_with_other_files_is_kept(self):
        job_id, record = self.job("one")
        extra = Path(record.path).with_name("notes.txt")
        extra.write_text("mine")
        self.service.cleanup(job_id)
        self.assertTrue(extra.is_file())
        self.assertIsNotNone(self.index.get(record.workspace_id))

    def test_a_busy_record_is_tried_again_by_the_next_sweep(self):
        job_id, record = self.job("one")
        key = self.workspaces._submission_operation_key(record.project_identity, record.label)
        real = self.index.operation_lock
        with real(key), unittest.mock.patch.object(
                self.index, "operation_lock", lambda operation: real(operation, timeout_seconds=0)):
            self.assertFalse(self.service.retention_sweep(retention_days=0)["ok"])
        self.assertEqual(self.jobs.get(job_id)["cleanup_state"], "retained")
        self.assertTrue(self.service.retention_sweep(retention_days=0)["ok"])
        self.assertEqual(self.traces(), self.before)

    def test_a_sweep_that_stopped_after_the_file_is_finished_by_the_next(self):
        _job_id, record = self.job("one")
        Path(record.path).unlink()
        self.assertTrue(self.service.retention_sweep(retention_days=0)["ok"])
        self.assertEqual(self.traces(), self.before)

    def test_a_lock_path_that_is_a_link_is_refused_at_the_deadline(self):
        import time
        key = "linked"
        path = self.index._lock_path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        (path.parent / "elsewhere").write_text("")
        path.symlink_to(path.parent / "elsewhere")
        started = time.monotonic()
        with self.assertRaises(WorkspaceIndexError):
            with self.index.operation_lock(key, timeout_seconds=0.2):
                pass
        self.assertLess(time.monotonic() - started, 2)

    def test_a_lock_on_a_removed_file_excludes_nobody_and_is_not_used(self):
        key, record = "request", self.index.register("p", "one")
        waiting, entered = threading.Event(), threading.Event()

        def wait():
            waiting.set()
            with self.index.operation_lock(key):
                entered.set()
                with self.assertRaises(WorkspaceIndexError):
                    with WorkspaceRepository(self.index.index_path, self.index.legacy_root).operation_lock(
                            key, timeout_seconds=0):
                        pass
                self.excluded = True
        self.excluded = False
        waiter = threading.Thread(target=wait)
        with self.index.operation_lock(key):
            waiter.start()
            waiting.wait(5)
            self.assertFalse(entered.wait(0.2))
            self.index.forget_request(record.workspace_id, key)
        waiter.join(10)
        self.assertTrue(self.excluded)


if __name__ == "__main__":
    unittest.main()
