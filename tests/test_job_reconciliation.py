import json
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from sandbox.application.job_service import JobService
from sandbox.application.context import durable_job_dependencies
from sandbox.application.target_service import TargetResolutionError
from sandbox.jobs.models import JobSubmission, Lifecycle, SourceIdentity, TargetRequest
from sandbox.jobs.process import ProcessIdentity
from sandbox.jobs.registry import JobRepository, JobTransitionConflict
from sandbox.jobs.scheduler import JobScheduler
from sandbox.jobs.storage import JobStorage
from tests.subprocess_support import synthetic_environment


BOOT = "11111111-2222-3333-4444-555555555555"
OTHER_BOOT = "22222222-3333-4444-5555-666666666666"


class JobReconciliationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.repository = JobRepository(Path(self.temp.name) / "jobs.sqlite")
        self.service = JobService(self.repository, JobStorage(self.temp.name, free_disk_reserve=0), None,
                                  launcher=lambda _descriptor: None)

    def tearDown(self):
        self.repository.close()
        self.temp.cleanup()

    def _running(self):
        row, _ = self.repository.accept(JobSubmission(
            "test", self.temp.name, "project", "local", "default", ("echo", "ok"), 60,
            SourceIdentity("source")))
        self.repository.transition(row["job_id"], "running")
        return row

    def _queued(self, *, age_seconds):
        row, _ = self.repository.accept(JobSubmission(
            "test", self.temp.name, "project", "local", "default", ("echo", "ok"), 60,
            SourceIdentity("source")))
        self.repository.transition(row["job_id"], "queued", queue_reason="workspace_or_capacity_busy")
        stamp = (datetime.now(timezone.utc) - timedelta(seconds=age_seconds)).isoformat().replace("+00:00", "Z")
        self.repository.connection.execute(
            "UPDATE jobs SET accepted_at=? WHERE job_id=?", (stamp, row["job_id"]))
        self.repository.connection.commit()
        return row

    def _matrix(self, *, age_seconds):
        parent, _ = self.repository.accept(JobSubmission(
            "matrix", self.temp.name, "project", "local", "matrix-parent",
            ("sandbox-matrix-parent",), 60, SourceIdentity("source")))
        child, _ = self.repository.accept(JobSubmission(
            "ci", self.temp.name, "project", "local", "cell-one", ("echo", "ok"), 60,
            SourceIdentity("source"), parent_job_id=parent["job_id"]))
        self.repository.transition(child["job_id"], "queued", queue_reason="workspace_or_capacity_busy")
        stamp = (datetime.now(timezone.utc) - timedelta(seconds=age_seconds)).isoformat().replace("+00:00", "Z")
        self.repository.connection.execute(
            "UPDATE jobs SET accepted_at=? WHERE job_id=?", (stamp, parent["job_id"]))
        self.repository.connection.commit()
        return parent, child

    def test_reconcile_never_expires_a_matrix_parent_that_owns_active_children(self):
        """Feedback 2672614f: the parent went interrupted while its child ran."""
        parent, child = self._matrix(age_seconds=60 + 25 * 3600)
        self.repository.transition(child["job_id"], "running")
        result = self.service.reconcile_startup()
        self.assertNotIn(parent["job_id"], result["interrupted"])
        self.assertNotIn(self.repository.get(parent["job_id"])["lifecycle"],
                         {"interrupted", "cancelled", "failed"})

    def test_reconcile_settles_an_old_matrix_from_its_finished_child(self):
        parent, child = self._matrix(age_seconds=7 * 3600)
        self.repository.transition(child["job_id"], "succeeded")

        self.service.reconcile_startup()

        outcome = self.service.get(parent["job_id"])
        self.assertEqual(outcome["lifecycle"], "succeeded")
        self.assertEqual(outcome["children"][0]["job_id"], child["job_id"])
        self.assertEqual(outcome["result"]["passed"], 1)

    def test_expired_empty_matrix_refuses_a_late_original_child(self):
        parent, child = self._matrix(age_seconds=7 * 3600)
        self.repository.connection.execute("DELETE FROM jobs WHERE job_id=?", (child["job_id"],))

        self.service.reconcile_startup()

        outcome = self.repository.get(parent["job_id"])
        self.assertEqual(outcome["lifecycle"], "interrupted")
        self.assertEqual(outcome["termination_reason"], "matrix_expired")
        with self.assertRaises(JobTransitionConflict):
            self.repository.accept(JobSubmission(
                "ci", self.temp.name, "project", "local", "late-cell", ("/bin/true",),
                60, SourceIdentity("source"), parent_job_id=parent["job_id"]))

    def test_a_child_accepted_during_matrix_expiry_keeps_the_parent_active(self):
        parent, child = self._matrix(age_seconds=7 * 3600)
        self.repository.transition(child["job_id"], "succeeded")
        transition = self.repository.transition

        def accept_during_transition(job_id, target, **fields):
            if "quiescent_matrix_members" in fields:
                self.repository.accept(JobSubmission(
                    "ci", self.temp.name, "project", "local", "late-cell", ("/bin/true",),
                    60, SourceIdentity("source"), parent_job_id=parent["job_id"]))
            return transition(job_id, target, **fields)

        with patch.object(self.repository, "transition", side_effect=accept_during_transition):
            self.service.reconcile_startup()

        self.assertEqual(self.repository.get(parent["job_id"])["lifecycle"], "queued")
        self.assertEqual(len(self.repository.children(parent["job_id"])), 2)

    def test_a_status_read_never_settles_a_parent_while_a_late_child_runs(self):
        parent, child = self._matrix(age_seconds=0)
        self.repository.transition(child["job_id"], "succeeded")
        transition = self.repository.transition
        late = []

        def admit_during_settle(job_id, target, **fields):
            # The parent's settle races a child admitted after its member read.
            if job_id == parent["job_id"] and Lifecycle(target) is Lifecycle.SUCCEEDED and not late:
                row, _ = self.repository.accept(JobSubmission(
                    "ci", self.temp.name, "project", "local", "late-cell", ("/bin/true",),
                    60, SourceIdentity("source"), parent_job_id=parent["job_id"]))
                transition(row["job_id"], "running")
                late.append(row["job_id"])
            return transition(job_id, target, **fields)

        with patch.object(self.repository, "transition", side_effect=admit_during_settle):
            self.service.get(parent["job_id"])

        self.assertEqual(len(late), 1)
        self.assertEqual(self.repository.get(late[0])["lifecycle"], "running")
        self.assertNotIn(self.repository.get(parent["job_id"])["lifecycle"],
                         {"succeeded", "failed", "timed_out", "cancelled", "interrupted"})
        self.repository.transition(late[0], "succeeded")
        outcome = self.service.get(parent["job_id"])
        self.assertEqual(outcome["lifecycle"], "succeeded")
        self.assertEqual(len(outcome["children"]), 2)

    def test_newer_active_rows_never_starve_an_expired_empty_matrix(self):
        parent, child = self._matrix(age_seconds=7 * 3600)
        self.repository.connection.execute("DELETE FROM jobs WHERE job_id=?", (child["job_id"],))
        self.repository.connection.commit()
        newer = [self._queued(age_seconds=60)["job_id"] for _ in range(205)]

        for _tick in range(2):
            self.service.reconcile_startup()
            if self.repository.get(parent["job_id"])["lifecycle"] == "interrupted":
                break

        outcome = self.repository.get(parent["job_id"])
        self.assertEqual(outcome["lifecycle"], "interrupted")
        self.assertEqual(outcome["termination_reason"], "matrix_expired")
        self.assertEqual({self.repository.get(job_id)["lifecycle"] for job_id in newer}, {"queued"})

    def test_ci_queue_expires_in_six_hours_at_reconciliation_and_admission(self):
        for observe in (self.service.reconcile_startup, None):
            stale = self._queued(age_seconds=7 * 3600)["job_id"]
            fresh = self._queued(age_seconds=5 * 3600)["job_id"]
            for job_id in (stale, fresh):
                self.repository.connection.execute("UPDATE jobs SET kind='ci' WHERE job_id=?", (job_id,))
            if observe:
                observe()
            else:
                self.service.get(stale, reconcile=False)
            self.assertEqual(self.repository.get(stale)["termination_reason"], "queue_expired")
            self.assertEqual(self.repository.get(fresh)["lifecycle"], "queued")

    def test_ci_log_expires_after_three_days_and_other_jobs_keep_the_previous_age(self):
        logs = {}
        for kind, label, age in (("ci", "ci-old", 4), ("ci", "ci-fresh", 2), ("exec", "exec-old", 4)):
            row, _ = self.repository.accept(JobSubmission(
                kind, self.temp.name, "project", "local", label, ("/bin/true",), 60,
                SourceIdentity("source")))
            job_id = row["job_id"]
            self.repository.transition(job_id, "running")
            self.repository.transition(job_id, "succeeded")
            finished = (datetime.now(timezone.utc) - timedelta(days=age)).isoformat().replace("+00:00", "Z")
            self.repository.connection.execute("UPDATE jobs SET finished_at=? WHERE job_id=?", (finished, job_id))
            log = self.service.storage.job_dir(job_id, create=True) / "output" / "fixture.log"
            log.parent.mkdir()
            log.write_text("synthetic output", encoding="utf-8")
            logs[label] = log

        self.assertTrue(self.service.retention_sweep()["ok"])

        self.assertFalse(logs["ci-old"].exists())
        self.assertTrue(logs["ci-fresh"].exists())
        self.assertTrue(logs["exec-old"].exists())

    def test_terminal_parent_with_active_child_reports_and_cancels_it(self):
        parent, child = self._matrix(age_seconds=0)
        # An older runtime could persist the parent terminal before its child.
        self.repository.transition(parent["job_id"], "queued")
        self.repository.transition(parent["job_id"], "interrupted",
                                   termination_reason="queue_expired")
        status = self.service.get(parent["job_id"])
        self.assertEqual(status["lifecycle"], "interrupted")
        self.assertEqual(status["health"], "orphaned")
        self.assertEqual(status["active_children"], [child["job_id"]])
        cancelled = self.service.cancel(parent["job_id"])
        self.assertEqual([item["job_id"] for item in cancelled["cancelled_children"]],
                         [child["job_id"]])
        self.assertEqual(self.repository.get(child["job_id"])["lifecycle"], "cancelled")
        self.assertEqual(self.service.get(parent["job_id"])["active_children"], [])

    def test_queued_job_past_deadline_and_grace_is_interrupted_as_queue_expired(self):
        stale = self._queued(age_seconds=60 + 25 * 3600)
        fresh = self._queued(age_seconds=120)
        result = self.service.reconcile_startup()
        self.assertEqual(result["interrupted"], [stale["job_id"]])
        self.assertEqual(self.repository.get(stale["job_id"])["termination_reason"], "queue_expired")
        self.assertEqual(self.repository.get(fresh["job_id"])["lifecycle"], "queued")

    def test_an_accepted_job_whose_supervisor_never_started_fails_after_the_launch_grace(self):
        """A launch lost with its launcher (service stopped mid systemd-run) is not accepted forever."""
        from sandbox.application.job_service import SUPERVISOR_LAUNCH_GRACE_SECONDS

        def accepted(age_seconds, label):
            row, _ = self.repository.accept(JobSubmission(
                "test", self.temp.name, "project", "local", label, ("echo", "ok"), 60,
                SourceIdentity("source")))
            stamp = (datetime.now(timezone.utc) - timedelta(seconds=age_seconds)).isoformat().replace("+00:00", "Z")
            self.repository.connection.execute(
                "UPDATE jobs SET updated_at=? WHERE job_id=?", (stamp, row["job_id"]))
            self.repository.connection.commit()
            return row

        lost = accepted(SUPERVISOR_LAUNCH_GRACE_SECONDS + 60, "lost")
        launching = accepted(5, "launching")
        started = accepted(SUPERVISOR_LAUNCH_GRACE_SECONDS + 60, "started")
        self.repository.put_process_identity(started["job_id"], host_boot_id=BOOT, supervisor_pid=101,
            supervisor_start_identity="start", supervisor_nonce_hash="nonce")
        result = self.service.reconcile_startup()
        self.assertIn(lost["job_id"], result["interrupted"])
        row = self.repository.get(lost["job_id"])
        self.assertEqual((row["lifecycle"], row["termination_reason"]), ("failed", "supervisor_launch_failed"))
        self.assertEqual(self.repository.get(launching["job_id"])["lifecycle"], "accepted")
        self.assertEqual(self.repository.get(started["job_id"])["lifecycle"], "accepted")
        # A replay of the lost request sees its outcome, not "accepted".
        replay = self.service.get(lost["job_id"])
        self.assertEqual(replay["lifecycle"], "failed")
        # A supervisor that moves the job to running after the check wins.
        racing = accepted(SUPERVISOR_LAUNCH_GRACE_SECONDS + 60, "racing")
        original = self.repository.snapshot

        def snapshot_then_start(job_id):
            view = original(job_id)
            if job_id == racing["job_id"]:
                self.repository.transition(job_id, "running")
            return view
        with patch.object(self.repository, "snapshot", side_effect=snapshot_then_start):
            result = self.service.reconcile_startup()
        self.assertNotIn(racing["job_id"], result["interrupted"])
        self.assertEqual(self.repository.get(racing["job_id"])["lifecycle"], "running")

    def test_a_stdin_exec_waiting_for_a_slot_is_not_a_lost_launch_before_its_deadline(self):
        """Fable [4]: _await_input_slot keeps the row accepted, no supervisor, for minutes."""
        import json
        from sandbox.application.job_service import SUPERVISOR_LAUNCH_GRACE_SECONDS

        def waiting(label, deadline_offset, deadline_text=None):
            row, _ = self.repository.accept(JobSubmission(
                "test", self.temp.name, "project", "local", label, ("echo", "ok"), 60,
                SourceIdentity("source")))
            now = datetime.now(timezone.utc)
            stamp = (now - timedelta(seconds=SUPERVISOR_LAUNCH_GRACE_SECONDS + 60)).isoformat().replace("+00:00", "Z")
            deadline = deadline_text or (now + timedelta(seconds=deadline_offset)).isoformat().replace("+00:00", "Z")
            provenance = json.dumps({"server_cli.stdin_sha256": "a" * 64, "server_cli.stdin_size": "3",
                                     "server_cli.absolute_deadline_at": deadline})
            self.repository.connection.execute(
                "UPDATE jobs SET updated_at=?, execution_policy_provenance_json=? WHERE job_id=?",
                (stamp, provenance, row["job_id"]))
            self.repository.connection.commit()
            return row

        live = waiting("live", 600)
        expired = waiting("expired", -30)
        # Got its slot, then lost its launch: the grace rule, not the exec deadline.
        slotted = waiting("slotted", 600)
        self.repository.connection.execute(
            "INSERT INTO host_capacity_leases(slot,job_id,acquired_at,heartbeat_at) VALUES(?,?,?,?)",
            (1, slotted["job_id"], "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00"))
        self.repository.connection.commit()
        unreadable = waiting("unreadable", 0, deadline_text="not a time")
        result = self.service.reconcile_startup()
        self.assertIn(slotted["job_id"], result["interrupted"])
        self.assertIn(unreadable["job_id"], result["interrupted"])
        self.assertNotIn(live["job_id"], result["interrupted"])
        self.assertEqual(self.repository.get(live["job_id"])["lifecycle"], "accepted")
        # Past its own deadline its admitting process is gone: a lost launch after all.
        self.assertIn(expired["job_id"], result["interrupted"])
        self.assertEqual(self.repository.get(expired["job_id"])["termination_reason"], "supervisor_launch_failed")

    def test_old_active_rows_beyond_the_newest_page_are_still_reconciled(self):
        stale = self._queued(age_seconds=60 + 25 * 3600)
        for _ in range(3):
            done, _ = self.repository.accept(JobSubmission(
                "test", self.temp.name, "project", "local", "default", ("echo", "ok"), 60,
                SourceIdentity("source")))
            self.repository.transition(done["job_id"], "cancelled")
        result = self.service.reconcile_startup(limit=1)
        self.assertIn(stale["job_id"], result["interrupted"])

    def test_host_boot_change_is_interrupted_without_claiming_success(self):
        row = self._running()
        self.repository.put_process_identity(row["job_id"], host_boot_id=BOOT, supervisor_pid=101,
            supervisor_start_identity="start", supervisor_nonce_hash="nonce")
        observed = ProcessIdentity(OTHER_BOOT, 101, "start", "nonce")
        with patch("sandbox.application.job_service.capture_process_identity", return_value=observed):
            result = self.service.reconcile_startup()
        state = self.repository.get(row["job_id"])
        self.assertEqual(result["interrupted"], [row["job_id"]])
        self.assertEqual(state["lifecycle"], "interrupted")
        self.assertEqual(state["termination_reason"], "supervisor_lost")

    def test_missing_child_identity_remains_running_without_loss_proof(self):
        row = self._running()
        self.repository.put_process_identity(row["job_id"], host_boot_id=BOOT, supervisor_pid=101,
            supervisor_start_identity="supervisor", supervisor_nonce_hash="nonce", child_pid=202,
            child_pgid=202, child_start_identity="child")

        def capture(pid):
            if pid == 101:
                return ProcessIdentity(BOOT, 101, "supervisor", "")
            return None

        with patch("sandbox.application.job_service.capture_process_identity", side_effect=capture):
            result = self.service.reconcile_startup()
        state = self.repository.get(row["job_id"])
        self.assertEqual(result["interrupted"], [])
        self.assertEqual(state["lifecycle"], "running")
        self.assertIsNone(state["termination_reason"])

    def test_missing_child_waits_for_verified_supervisor_terminalization_on_read(self):
        row = self._running()
        self.repository.put_process_identity(row["job_id"], host_boot_id=BOOT, supervisor_pid=101,
            supervisor_start_identity="supervisor", supervisor_nonce_hash="nonce", child_pid=202,
            child_pgid=202, child_start_identity="child")
        now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        self.repository.put_heartbeat(row["job_id"], supervisor_at=now,
            health_evidence={"process_alive": True})

        def capture(pid):
            if pid == 101:
                return ProcessIdentity(BOOT, 101, "supervisor", "")
            return None

        with patch("sandbox.jobs.health.capture_process_identity", side_effect=capture), \
                patch("sandbox.jobs.health.os.kill", side_effect=ProcessLookupError):
            state = self.service.get(row["job_id"])
        self.assertEqual(state["lifecycle"], "running")
        self.assertEqual(state["health"], "active")
        self.assertIn("verified supervisor finalizes",
                      " ".join(state["health_evidence"]["reasons"]))

    def test_child_identity_mismatch_still_interrupts_with_live_supervisor(self):
        row = self._running()
        self.repository.put_process_identity(row["job_id"], host_boot_id=BOOT, supervisor_pid=101,
            supervisor_start_identity="supervisor", supervisor_nonce_hash="nonce", child_pid=202,
            child_pgid=202, child_start_identity="child")

        def capture(pid):
            if pid == 101:
                return ProcessIdentity(BOOT, 101, "supervisor", "")
            return ProcessIdentity(BOOT, 202, "different-child", "")

        with patch("sandbox.application.job_service.capture_process_identity", side_effect=capture):
            self.service.reconcile_startup()
        state = self.repository.get(row["job_id"])
        self.assertEqual(state["lifecycle"], "interrupted")
        self.assertEqual(state["termination_reason"], "child_process_identity_mismatch")

    def test_on_read_orphaned_child_identity_is_interrupted(self):
        row = self._running()
        self.repository.put_process_identity(row["job_id"], host_boot_id=BOOT, supervisor_pid=101,
            supervisor_start_identity="supervisor", supervisor_nonce_hash="nonce", child_pid=202,
            child_pgid=202, child_start_identity="stale-child")

        def capture(pid):
            if pid == 202:
                return ProcessIdentity(BOOT, 202, "different-child", "")
            return None

        with patch("sandbox.jobs.health.capture_process_identity", side_effect=capture), \
                patch("sandbox.jobs.health.os.kill", return_value=None), \
                patch("sandbox.jobs.health.process_absence_proven", return_value=True), \
                patch("sandbox.application.job_service.capture_process_identity", return_value=None), \
                patch("sandbox.application.job_service.process_absence_proven", return_value=True):
            state = self.service.get(row["job_id"])
        self.assertEqual(state["lifecycle"], "interrupted")
        self.assertEqual(state["termination_reason"], "orphaned_process_identity")

    def test_stale_heartbeat_and_terminal_rows_keep_truthful_lifecycles(self):
        stale = self._running()
        old = (datetime.now(timezone.utc) - timedelta(seconds=601)).isoformat().replace("+00:00", "Z")
        self.repository.put_heartbeat(stale["job_id"], supervisor_at=old, health_evidence={})
        state = self.service.get(stale["job_id"])
        self.assertEqual(state["lifecycle"], "running")
        self.assertIsNone(state["termination_reason"])
        self.assertEqual(state["health"], "supervisor_unresponsive")
        self.assertIsNone(state["health_evidence"]["supervisor_identity_valid"])

        terminal = self._running()
        self.repository.transition(terminal["job_id"], "succeeded", exit_code=0)
        self.assertEqual(self.service.reconcile_startup()["interrupted"], [])
        self.assertEqual(self.repository.get(terminal["job_id"])["lifecycle"], "succeeded")

    def test_service_composition_runs_bounded_startup_reconciliation(self):
        with tempfile.TemporaryDirectory() as temp, \
                patch("sandbox.core._paths.RUNTIME_DIR", Path(temp)), \
                patch.object(JobService, "reconcile_startup",
                             return_value={"ok": True, "interrupted": [],
                                           "released_leases": []}) as reconcile:
            dependencies = durable_job_dependencies()
            self.addCleanup(dependencies["job_service"].repository.close)

        reconcile.assert_called_once_with()

    def test_composed_target_service_uses_one_configured_remote_and_preserves_explicit_precedence(self):
        import sandbox_core as sc

        remotes = {"alpha": {"provisioned": True}}
        def lookup(name):
            if name is None:
                raise AssertionError("name lookup cannot enumerate remotes")
            return remotes.get(name)
        with tempfile.TemporaryDirectory() as temp, \
                patch("sandbox.core._paths.RUNTIME_DIR", Path(temp)), \
                patch.object(sc, "load_project_config", return_value={
                    "root": "/tmp/project", "runtime": {"default": "local"},
                }), \
                patch("sandbox.core._remote.list_remotes", return_value=remotes), \
                patch("sandbox.core._remote.get_remote", side_effect=lookup), \
                patch.object(JobService, "reconcile_startup",
                             return_value={"ok": True, "interrupted": [],
                                           "released_leases": []}):
            dependencies = durable_job_dependencies()
            self.addCleanup(dependencies["job_service"].repository.close)
            service = dependencies["target_service"]

            inferred = service.resolve(TargetRequest("/tmp/project"))
            explicit_local = service.resolve(TargetRequest("/tmp/project", local=True))
            explicit_remote = service.resolve(TargetRequest("/tmp/project", remote="alpha"))

        self.assertEqual((inferred.kind, inferred.remote_name), ("remote", "alpha"))
        self.assertEqual(inferred.sources["remote_selection"], "single-configured")
        self.assertEqual((explicit_local.kind, explicit_local.remote_name), ("local", None))
        self.assertEqual(explicit_local.sources["remote_selection"], "explicit")
        self.assertEqual((explicit_remote.kind, explicit_remote.remote_name), ("remote", "alpha"))
        self.assertEqual(explicit_remote.sources["remote_selection"], "explicit")

    def test_composed_target_service_fails_closed_on_ambiguous_remote_catalog(self):
        import sandbox_core as sc

        remotes = {
            "alpha": {"provisioned": True},
            "beta": {"provisioned": True},
        }
        def lookup(name):
            if name is None:
                raise AssertionError("name lookup cannot enumerate remotes")
            return remotes.get(name)
        with tempfile.TemporaryDirectory() as temp, \
                patch("sandbox.core._paths.RUNTIME_DIR", Path(temp)), \
                patch.object(sc, "load_project_config", return_value={
                    "root": "/tmp/project", "runtime": {"default": "local"},
                }), \
                patch("sandbox.core._remote.list_remotes", return_value=remotes), \
                patch("sandbox.core._remote.get_remote", side_effect=lookup), \
                patch.object(JobService, "reconcile_startup",
                             return_value={"ok": True, "interrupted": [],
                                           "released_leases": []}):
            dependencies = durable_job_dependencies()
            self.addCleanup(dependencies["job_service"].repository.close)
            with self.assertRaisesRegex(TargetResolutionError, "multiple configured remotes"):
                dependencies["target_service"].resolve(TargetRequest("/tmp/project"))


class UncertainStopTests(unittest.TestCase):
    """A job whose supervisor could not prove its stop is settled once its work is gone."""

    def setUp(self):
        self.temp = self.enterContext(tempfile.TemporaryDirectory())
        self.repository = JobRepository(Path(self.temp) / "jobs.sqlite")
        self.addCleanup(self.repository.close)
        self.scheduler = JobScheduler(self.repository, min_free_memory_mb=0, min_free_disk_mb=0)
        self.service = JobService(self.repository, JobStorage(self.temp, free_disk_reserve=0), None,
                                  scheduler=self.scheduler, launcher=lambda _descriptor: None)
        self.boot = self.enterContext(patch("sandbox.jobs.process._boot_id", return_value=BOOT))

    def process(self, *, live=False):
        """A real process in its own group, already reaped unless ``live``."""
        command = subprocess.Popen([sys.executable, "-S", "-c", "input()"], stdin=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL, start_new_session=True,
                                   env=dict(synthetic_environment()))

        def end():
            command.kill()
            command.wait()
            command.stdin.close()
        if live:
            self.addCleanup(end)
        else:
            end()
        return command.pid

    def stuck(self, *, child=None, payload=None):
        """The row the supervisor leaves: cancelling, with its slot, lease and lock."""
        row, _ = self.repository.accept(JobSubmission(
            "server-cli", self.temp, "project", "local", "default", ("host", "exec"), 60,
            SourceIdentity("source")))
        job_id = row["job_id"]
        self.scheduler.acquire(row)
        child = child or self.process()
        self.repository.put_process_identity(
            job_id, host_boot_id=BOOT, supervisor_pid=self.process(),
            supervisor_start_identity="supervisor", supervisor_nonce_hash="nonce",
            child_pid=child, child_pgid=child, child_start_identity="child")
        connection = self.repository.connection
        connection.execute("CREATE TABLE IF NOT EXISTS exec_instance_locks "
                           "(lock_key TEXT PRIMARY KEY, job_id TEXT NOT NULL, acquired_at TEXT NOT NULL)")
        connection.execute("INSERT INTO exec_instance_locks VALUES('instance',?,'2026-01-01T00:00:00Z')", (job_id,))
        connection.commit()
        detail = {"owned_work_stopped": False, "stop_error": "TimeoutExpired", "owned_descendants": []}
        detail.update(payload or {})
        self.repository.transition(job_id, "running")
        self.repository.transition(job_id, "cancelling", termination_reason="supervisor_error",
                                   result_json=json.dumps(detail))
        self.repository.append_event(job_id, "supervisor_stop_uncertain", detail)
        return job_id

    def held(self, job_id):
        return [self.repository.connection.execute(
            f"SELECT COUNT(*) FROM {table} WHERE job_id=?", (job_id,)).fetchone()[0]
            for table in ("host_capacity_leases", "workspace_leases", "exec_instance_locks")]

    def assert_settled(self, job_id):
        self.assertEqual(self.held(job_id), [1, 1, 1])
        self.assertIn(job_id, self.service.reconcile_startup()["interrupted"])
        row = self.repository.get(job_id)
        self.assertEqual((row["lifecycle"], row["termination_reason"]), ("interrupted", "supervisor_error"))
        self.assertIsNotNone(row["finished_at"])
        self.assertEqual(self.held(job_id), [0, 0, 0])
        result = json.loads(row["result_json"])
        self.assertFalse(result["owned_work_stopped"], "only the supervisor can claim that")
        # A later pass finds an ended job and changes nothing.
        self.assertNotIn(job_id, self.service.reconcile_startup()["interrupted"])
        return result

    def assert_still_held(self, job_id):
        for _ in range(2):
            self.assertNotIn(job_id, self.service.reconcile_startup()["interrupted"])
        self.assertEqual(self.repository.get(job_id)["lifecycle"], "cancelling")
        self.assertEqual(self.held(job_id), [1, 1, 1])
        with self.assertRaises(ValueError):
            self.repository.release_leases(job_id)

    def test_it_ends_and_frees_everything_once_its_recorded_processes_are_gone(self):
        descendant = self.process()
        job_id = self.stuck(payload={"owned_descendants": [descendant]})
        self.assertIn(descendant, self.assert_settled(job_id)["cessation"]["recorded_pids"])

    def test_a_wordpress_exec_keeps_its_instance_until_a_restart_because_its_container_may_live(self):
        job_id = self.stuck()
        self.repository.connection.execute("UPDATE jobs SET kind='wordpress-exec' WHERE job_id=?", (job_id,))
        self.repository.connection.commit()
        self.assert_still_held(job_id)
        self.boot.return_value = OTHER_BOOT
        self.assert_settled(job_id)

    def test_it_ends_after_a_host_restart_whatever_was_recorded(self):
        job_id = self.stuck(child=self.process(live=True), payload={"owned_descendants": None})
        self.boot.return_value = OTHER_BOOT
        self.assertTrue(self.assert_settled(job_id)["cessation"]["boot_changed"])

    def test_it_keeps_everything_while_a_recorded_descendant_lives(self):
        self.assert_still_held(self.stuck(payload={"owned_descendants": [self.process(live=True)]}))

    def test_it_keeps_everything_while_its_process_group_has_a_member(self):
        group = self.process(live=True)
        job_id = self.stuck()
        self.repository.connection.execute("UPDATE process_identities SET child_pgid=? WHERE job_id=?",
                                           (group, job_id))
        self.repository.connection.commit()
        self.assert_still_held(job_id)

    def test_it_keeps_everything_when_its_descendants_or_the_boot_are_unknown(self):
        self.assert_still_held(self.stuck(payload={"owned_descendants": None}))

    def test_it_keeps_everything_when_the_boot_identity_is_unreadable(self):
        job_id = self.stuck()
        self.boot.return_value = None
        self.assert_still_held(job_id)

    def test_a_second_uncertain_stop_after_a_proof_fences_the_job_again(self):
        job_id = self.stuck()
        self.repository.append_event(job_id, "supervisor_stop_resolved", {})
        self.repository.append_event(job_id, "supervisor_stop_uncertain",
                                     {"owned_descendants": [self.process(live=True)]})
        self.assert_still_held(job_id)
