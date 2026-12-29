"""Declared artifacts stay retrievable whatever way a job ends."""
import contextlib
import errno
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from sandbox.application.job_service import JobService
from sandbox.application.job_wait import JobObserver
from sandbox.commands import jobs_runtime
from sandbox.jobs import artifacts
from sandbox.jobs.models import Health, JobSubmission, SourceIdentity
from sandbox.jobs.process import ProcessIdentity, capture_process_identity
from sandbox.jobs.registry import JobRepository
from sandbox.jobs.scheduler import JobScheduler
from sandbox.jobs.storage import JobStorage
from sandbox.jobs.supervisor import run_descriptor
from sandbox.services.redaction import redact_structure
from tests.subprocess_support import synthetic_environment

BOOT = "11111111-2222-3333-4444-555555555555"
OTHER_BOOT = "22222222-3333-4444-5555-666666666666"
TERMINAL = {"succeeded", "failed", "timed_out", "cancelled", "interrupted"}
UNTIL_GO = "while [ ! -e go ]; do sleep .02; done"


class FailedJobArtifactTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name) / "home"
        self.project = Path(temp.name) / "project"
        self.project.mkdir()
        self.repository = JobRepository(self.home / "registry.sqlite")
        self.addCleanup(self.repository.close)
        self.storage = JobStorage(self.home, free_disk_reserve=0)
        # Each test runs the supervisor itself, or leaves the job unlaunched.
        self.service = JobService(self.repository, self.storage, components=None, launcher=lambda _path: None)

    def _submit(self, script, *, paths=("report.xml", "absent.png"), service=None, **options):
        options = {"deadline_seconds": 20, "cancel_grace_seconds": 1, **options}
        deadline = options.pop("deadline_seconds")
        return (service or self.service).submit(JobSubmission(
            "test", str(self.project), "p", "local", "w", ("/bin/sh", "-c", script), deadline,
            SourceIdentity("source"), artifact_paths=paths, **options))["job_id"]

    def _launchable(self, job_id):
        """The job's descriptor, whose command gets a synthetic environment, not this process's."""
        path = self.storage.job_dir(job_id) / "descriptor.json"
        descriptor = json.loads(path.read_text())
        path.write_text(json.dumps({**descriptor, "environment": dict(synthetic_environment())}))
        return path

    @contextlib.contextmanager
    def _supervised(self, job_id):
        """A live supervisor in a thread; its command ends once the project holds ``go``.

        Yields a function that lets it end and waits for its result.
        """
        codes = []
        thread = threading.Thread(
            target=lambda path: codes.append(run_descriptor(path)), args=(self._launchable(job_id),), daemon=True)

        def finish():
            (self.project / "go").touch()
            thread.join(30)
            self.assertFalse(thread.is_alive())
            return codes[0]

        thread.start()
        try:
            until = time.monotonic() + 15
            while not (self.repository.snapshot(job_id)["process"] or {}).get("child_pid") \
                    and time.monotonic() < until:
                time.sleep(.02)
            yield finish
        finally:
            finish()
            (self.project / "go").unlink()

    def _child_pid_reused(self, job_id):
        """What a reconciler sees once the reaped child's PID belongs to another process."""
        child_pid = self.repository.snapshot(job_id)["process"]["child_pid"]

        def capture(pid):
            identity = capture_process_identity(os.getpid() if pid == child_pid else pid)
            return replace(identity, pid=pid, start_identity="another process") if pid == child_pid else identity

        return patch("sandbox.application.job_service.capture_process_identity", side_effect=capture)

    def _run(self, script, **options):
        job_id = self._submit(script, **options)
        run_descriptor(self._launchable(job_id))
        return self.repository.snapshot(job_id)

    def _assert_kept(self, job_id, content=b"report"):
        rows = {row["declared_path"]: row for row in self.service.list_artifacts(job_id)}
        self.assertEqual(set(rows), {"report.xml", "absent.png"})
        kept, absent = rows["report.xml"], rows["absent.png"]
        self.assertEqual((kept["status"], kept["sha256"]), ("available", hashlib.sha256(content).hexdigest()))
        self.assertEqual(self.service.get_artifact(job_id, kept["artifact_id"]), content)
        self.assertEqual((absent["status"], absent["reason"]),
                         ("missing", "artifact does not exist: absent.png"))
        with self.assertRaisesRegex(RuntimeError, "artifact_unavailable: absent.png missing: artifact does not exist"):
            self.service.get_artifact(job_id, absent["artifact_id"])

    def test_a_failed_job_keeps_its_files_and_its_own_result(self):
        state = self._run("printf report > report.xml; exit 3")
        self.assertEqual((state["lifecycle"], state["exit_code"], state["termination_reason"]),
                         ("failed", 3, "exit_nonzero"))
        self._assert_kept(state["job_id"])

    def test_a_timed_out_job_keeps_its_files(self):
        state = self._run("printf report > report.xml; sleep 30", deadline_seconds=1)
        self.assertEqual((state["lifecycle"], state["termination_reason"]), ("timed_out", "deadline_exceeded"))
        self._assert_kept(state["job_id"])

    def test_a_stalled_job_keeps_its_files(self):
        state = self._run("printf report > report.xml; sleep 30", stall_seconds=1, cancel_on_stall=True)
        self.assertEqual((state["lifecycle"], state["termination_reason"]), ("cancelled", "cancelled_on_stall"))
        self._assert_kept(state["job_id"])

    def test_a_cancelled_job_keeps_its_files(self):
        def launch(_path):
            JobService(self.repository, self.storage, components=None)._launch(self._launchable(_path.parent.name))

        service = JobService(self.repository, self.storage, components=None, launcher=launch)
        job_id = self._submit("printf report > report.xml; touch ready; sleep 30", service=service)
        until = time.monotonic() + 15
        while not (self.project / "ready").exists() and time.monotonic() < until:
            time.sleep(.03)
        service.cancel(job_id)
        while (state := service.get(job_id))["lifecycle"] not in TERMINAL and time.monotonic() < until:
            time.sleep(.03)
        self.assertEqual((state["lifecycle"], state["termination_reason"]), ("cancelled", "cancelled_by_request"), state["result_json"])
        self._assert_kept(job_id)

    def test_a_job_ended_by_a_supervisor_error_keeps_its_files(self):
        def fail_once_written(*_args):
            until = time.monotonic() + 10
            while not (self.project / "ready").exists() and time.monotonic() < until:
                time.sleep(.02)
            raise RuntimeError("synthetic")

        with patch("sandbox.jobs.supervisor.append_metric", fail_once_written):
            state = self._run("printf report > report.xml; touch ready; sleep 30")
        self.assertEqual((state["lifecycle"], state["termination_reason"]), ("failed", "supervisor_error"))
        self._assert_kept(state["job_id"])

    def _running_without_supervisor(self, job_id):
        self.repository.transition(job_id, "running")
        self.repository.put_process_identity(
            job_id, host_boot_id=BOOT, supervisor_pid=101,
            supervisor_start_identity="start", supervisor_nonce_hash="nonce")
        observed = ProcessIdentity(OTHER_BOOT, 101, "start", "nonce")
        return patch("sandbox.application.job_service.capture_process_identity", return_value=observed)

    def _lose_supervisor(self, job_id):
        with self._running_without_supervisor(job_id):
            self.assertEqual(self.service.reconcile_startup()["interrupted"], [job_id])

    def test_an_interrupted_job_keeps_its_files_before_it_gives_up_its_workspace(self):
        job_id = self._submit("exit 0")
        (self.project / "report.xml").write_text("report")
        lifecycles = []
        collect = artifacts.collect

        def observed(*args, **kwargs):
            lifecycles.append(self.repository.get(job_id)["lifecycle"])
            return collect(*args, **kwargs)

        with patch("sandbox.jobs.artifacts.collect", observed):
            self._lose_supervisor(job_id)
        self.assertEqual(lifecycles, ["running"])
        self.assertEqual(self.repository.get(job_id)["termination_reason"], "supervisor_lost")
        self._assert_kept(job_id)

    def test_a_collection_the_lost_supervisor_began_is_not_repeated(self):
        job_id = self._submit("exit 0")
        (self.project / "report.xml").write_text("report")
        (self.storage.job_dir(job_id) / "artifacts").mkdir()
        self._lose_supervisor(job_id)
        rows = self.service.list_artifacts(job_id)
        self.assertEqual({row["status"] for row in rows}, {"not_collected"})
        self.assertEqual(len(rows), 2)

    def test_concurrent_reconcilers_hold_workspace_during_artifact_copy(self):
        for uncertain_stop in (False, True):
            with self.subTest(uncertain_stop=uncertain_stop):
                self._reconcile_during_a_copy(uncertain_stop)

    def _reconcile_during_a_copy(self, uncertain_stop):
        scheduler = JobScheduler(self.repository, min_free_memory_mb=0, min_free_disk_mb=0)
        service = JobService(self.repository, self.storage, components=None,
                             launcher=lambda _path: None, scheduler=scheduler)
        job_id = self._submit("exit 0", service=service)
        self.assertEqual([lease["job_id"] for lease in scheduler.active()], [job_id])
        (self.project / "report.xml").write_text("report")
        copying, finish, copy, results = threading.Event(), threading.Event(), artifacts._copy_exact, []

        def held_copy(*args):
            copying.set()
            if not finish.wait(30):
                raise RuntimeError("the test did not release the copy")
            return copy(*args)

        def first():
            repository = JobRepository(self.repository.path)
            try:
                scheduler = JobScheduler(repository, min_free_memory_mb=0, min_free_disk_mb=0)
                results.append(JobService(
                    repository, self.storage, components=None, launcher=lambda _path: None,
                    scheduler=scheduler).reconcile_startup()["interrupted"])
            finally:
                repository.close()

        with self._running_without_supervisor(job_id), patch("sandbox.jobs.artifacts._copy_exact", held_copy):
            if uncertain_stop:
                self.repository.append_event(job_id, "supervisor_stop_uncertain", {"owned_descendants": []})
            thread = threading.Thread(target=first, daemon=True)
            thread.start()
            try:
                self.assertTrue(copying.wait(30))
                with patch.object(service, "_finalize_terminal_workspace") as finalize:
                    self.assertEqual(service.reconcile_startup()["interrupted"], [])
                    with patch("sandbox.application.job_service.classify", return_value=(Health.ORPHANED, {})), \
                            patch.object(service, "_supervisor_is_owned", return_value=False):
                        self.assertEqual(service.get(job_id)["lifecycle"], "running")
                finalize.assert_not_called()
                self.assertEqual([lease["job_id"] for lease in scheduler.active()], [job_id])
                self.assertEqual(self.repository.snapshot(job_id)["artifacts"], [])
            finally:
                finish.set()
                thread.join(30)
        self.assertEqual(results, [[job_id]])
        self.assertEqual(self.repository.get(job_id)["lifecycle"], "interrupted")
        self.assertEqual(scheduler.active(), [])
        self._assert_kept(job_id)

    def test_a_supervisor_waits_for_a_collector_before_it_ends_the_job(self):
        scheduler = JobScheduler(self.repository, min_free_memory_mb=0, min_free_disk_mb=0)
        service = JobService(self.repository, self.storage, components=None,
                             launcher=lambda _path: None, scheduler=scheduler)
        job_id = self._submit("while [ ! -e go ]; do sleep .02; done; exit 3", service=service)
        (self.project / "report.xml").write_text("report")
        copying, waiting, finish = threading.Event(), threading.Event(), threading.Event()
        copy, claim, transition, order, errors = artifacts._copy_exact, artifacts._claim, JobRepository.transition, [], []

        def held_copy(*args):
            copying.set()
            if not finish.wait(30):
                raise RuntimeError("the test did not release the copy")
            order.append("copied")
            return copy(*args)

        def observed_claim(directory, *, wait):
            if wait:  # Only the supervisor waits. Prove that the lock is held right now.
                with self.assertRaises(artifacts.ArtifactCollectionBusy), claim(directory, wait=False):
                    pass
                waiting.set()
            return claim(directory, wait=wait)

        def observed_transition(repository, job, target, **fields):
            if str(getattr(target, "value", target)) in TERMINAL:
                order.append("ended")
            return transition(repository, job, target, **fields)

        def thread(work):
            def run():
                try:
                    work()
                except BaseException as exc:  # noqa: BLE001 - reported by the test
                    errors.append(exc)
            started = threading.Thread(target=run, daemon=True)
            started.start()
            return started

        def collect():
            repository = JobRepository(self.repository.path)
            try:
                self.assertTrue(artifacts.keep_after_loss(self.storage, repository, job_id))
            finally:
                repository.close()

        with patch("sandbox.jobs.artifacts._copy_exact", held_copy), \
                patch("sandbox.jobs.artifacts._claim", observed_claim), \
                patch.object(JobRepository, "transition", observed_transition):
            threads = [thread(lambda: run_descriptor(self._launchable(job_id)))]
            try:
                until = time.monotonic() + 15
                while self.repository.get(job_id)["lifecycle"] != "running" and time.monotonic() < until:
                    time.sleep(.02)
                threads.append(thread(collect))
                self.assertTrue(copying.wait(30), errors)
                (self.project / "go").touch()
                self.assertTrue(waiting.wait(30), errors)
                self.assertEqual(self.repository.get(job_id)["lifecycle"], "running")
                self.assertEqual([lease["job_id"] for lease in scheduler.active()], [job_id])
            finally:
                (self.project / "go").touch()
                finish.set()
                for started in threads:
                    started.join(30)
        self.assertEqual((errors, order), ([], ["copied", "ended"]))
        state = self.repository.get(job_id)
        self.assertEqual((state["lifecycle"], state["exit_code"]), ("failed", 3))
        self.assertEqual(scheduler.active(), [])
        self._assert_kept(job_id)

    def test_exit_zero_job_stays_succeeded_when_another_collector_finished(self):
        job_id = self._submit(UNTIL_GO, paths=("report.xml",))
        (self.project / "report.xml").write_text("report")
        collected, finalized, results = threading.Event(), threading.Event(), []
        keep = artifacts.keep_after_loss

        def held_keep(*args):
            kept = keep(*args)
            collected.set()
            finalized.wait(30)
            return kept

        def reconcile():
            repository = JobRepository(self.repository.path)
            try:
                results.append(JobService(repository, self.storage, components=None,
                                          launcher=lambda _path: None).reconcile_startup()["interrupted"])
            finally:
                repository.close()

        with self._supervised(job_id) as finish, self._child_pid_reused(job_id), \
                patch("sandbox.jobs.artifacts.keep_after_loss", held_keep):
            reconciler = threading.Thread(target=reconcile, daemon=True)
            reconciler.start()
            try:
                self.assertTrue(collected.wait(30))
                self.assertEqual([row["status"] for row in self.repository.snapshot(job_id)["artifacts"]], ["available"])
                code = finish()
            finally:
                finalized.set()
                reconciler.join(30)
        state = self.repository.snapshot(job_id)
        self.assertEqual((code, state["lifecycle"], state["exit_code"], state["termination_reason"]),
                         (0, "succeeded", 0, None), state["result_json"])
        self.assertEqual(results, [[]])
        row, = self.service.list_artifacts(job_id)
        self.assertEqual(self.service.get_artifact(job_id, row["artifact_id"]), b"report")

    def test_a_reconciler_that_ends_the_job_first_keeps_its_result_and_the_files(self):
        job_id = self._submit(UNTIL_GO, paths=("report.xml",))
        (self.project / "report.xml").write_text("report")
        transition, claim, held = JobRepository.transition, artifacts._claim, []

        def observed(repository, job, target, **fields):
            if str(getattr(target, "value", target)) == "interrupted":
                try:
                    with claim(self.storage.job_dir(job), wait=False):
                        held.append(False)
                except artifacts.ArtifactCollectionBusy:
                    held.append(True)
            return transition(repository, job, target, **fields)

        with self._supervised(job_id) as finish, self._child_pid_reused(job_id):
            with patch.object(JobRepository, "transition", observed):
                self.assertEqual(self.service.reconcile_startup()["interrupted"], [job_id])
            finish()
        self.assertEqual(held, [True])
        state = self.repository.get(job_id)
        self.assertEqual((state["lifecycle"], state["termination_reason"]),
                         ("interrupted", "child_process_identity_mismatch"))
        self.assertEqual([row["status"] for row in self.service.list_artifacts(job_id)], ["available"])

    def test_a_claim_that_cannot_be_checked_leaves_the_job_alone(self):
        job_id = self._submit("exit 0")
        (self.project / "report.xml").write_text("report")

        def no_descriptors(_directory, *, wait):
            raise OSError(errno.EMFILE, "Too many open files")

        with self._running_without_supervisor(job_id), patch.object(artifacts, "_claim", no_descriptors):
            self.assertEqual(self.service.reconcile_startup()["interrupted"], [])
        self.assertEqual(self.repository.get(job_id)["lifecycle"], "running")
        # A job directory that is gone has nothing to copy into: it may end.
        observed = ProcessIdentity(OTHER_BOOT, 101, "start", "nonce")
        with patch("sandbox.application.job_service.capture_process_identity", return_value=observed), \
                patch.object(artifacts, "_claim", side_effect=FileNotFoundError(errno.ENOENT, "gone")):
            self.assertEqual(self.service.reconcile_startup()["interrupted"], [job_id])

    def test_a_row_whose_bytes_are_gone_is_collected_again(self):
        job_id = self._submit(UNTIL_GO, paths=("report.xml",))
        (self.project / "report.xml").write_text("report")
        with self._supervised(job_id) as finish:
            self.assertTrue(artifacts.keep_after_loss(self.storage, self.repository, job_id))
            row, = self.repository.snapshot(job_id)["artifacts"]
            self.assertEqual(row["status"], "available")
            (self.storage.job_dir(job_id) / "artifacts" / row["artifact_id"]).unlink()
            finish()
        state = self.repository.get(job_id)
        self.assertEqual(state["lifecycle"], "succeeded", state["result_json"])
        kept, = self.service.list_artifacts(job_id)
        self.assertEqual(self.service.get_artifact(job_id, kept["artifact_id"]), b"report")

    def test_a_supervisor_finishes_a_collection_that_died_halfway(self):
        for paths, expected in ((("first", "second"), ("succeeded", None)),
                                (("first", "second", "absent"), ("failed", "supervisor_error"))):
            with self.subTest(paths=paths):
                job_id = self._submit(UNTIL_GO, paths=paths)
                (self.project / "first").write_text("one")
                (self.project / "second").write_text("two")
                with self._supervised(job_id) as finish:
                    self._collect_half_and_die(job_id)
                    rows = self.repository.snapshot(job_id)["artifacts"]
                    self.assertEqual([row["declared_path"] for row in rows], ["first"])
                    self.assertEqual(sorted(path.read_bytes() for path in (
                        self.storage.job_dir(job_id) / "artifacts").iterdir()), [b"one", b"tw"])
                    finish()
                state = self.repository.get(job_id)
                self.assertEqual((state["lifecycle"], state["termination_reason"]), expected, state["result_json"])
                kept = {row["declared_path"]: self.service.get_artifact(job_id, row["artifact_id"])
                        for row in self.service.list_artifacts(job_id) if row["status"] == "available"}
                self.assertEqual(kept, {"first": b"one", "second": b"two"})
                if "absent" in paths:
                    self.assertIn("artifact does not exist: absent", state["result_json"])

    def _collect_half_and_die(self, job_id):
        collector = subprocess.Popen([sys.executable, "-c", (
            "import sys\nfrom sandbox.jobs import artifacts\nfrom sandbox.jobs.registry import JobRepository\n"
            "from sandbox.jobs.storage import JobStorage\ncopy, calls = artifacts._copy_exact, []\n"
            "def half(source, target, size):\n"
            "    calls.append(size)\n"
            "    if len(calls) == 1: return copy(source, target, size)\n"
            "    target.write(source.read(size - 1)); target.flush(); print('half', flush=True); sys.stdin.read()\n"
            "artifacts._copy_exact = half\n"
            "artifacts.keep_after_loss(JobStorage(sys.argv[1], free_disk_reserve=0), JobRepository(sys.argv[2]), sys.argv[3])"),
            str(self.home), str(self.repository.path), job_id], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            text=True, cwd=Path(__file__).resolve().parents[1], env=synthetic_environment())
        try:
            self.assertEqual(collector.stdout.readline(), "half\n")
        finally:
            collector.kill()
            collector.communicate()

    def test_a_supervisor_collects_a_file_that_an_early_collector_did_not_find(self):
        job_id = self._submit(UNTIL_GO + "; printf report > report.xml", paths=("report.xml",))
        with self._supervised(job_id) as finish:
            self.assertTrue(artifacts.keep_after_loss(self.storage, self.repository, job_id))
            self.assertEqual([row["status"] for row in self.repository.snapshot(job_id)["artifacts"]], ["missing"])
            self.assertEqual(finish(), 0)
        row, = self.service.list_artifacts(job_id)
        self.assertEqual((self.repository.get(job_id)["lifecycle"], row["status"], row["reason"]),
                         ("succeeded", "available", None))
        self.assertEqual(self.service.get_artifact(job_id, row["artifact_id"]), b"report")

    def test_a_collector_that_died_does_not_hold_the_job(self):
        job_id = self._submit("exit 0")
        (self.project / "report.xml").write_text("report")
        holder = subprocess.Popen([sys.executable, "-c", (
            "import sys; from pathlib import Path; from sandbox.jobs.artifacts import _claim\n"
            "with _claim(Path(sys.argv[1]), wait=False):\n"
            "    (Path(sys.argv[1]) / 'artifacts').mkdir(); print('held', flush=True); sys.stdin.read()"),
            str(self.storage.job_dir(job_id))], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
            cwd=Path(__file__).resolve().parents[1], env=synthetic_environment())
        try:
            self.assertEqual(holder.stdout.readline(), "held\n")
            with self._running_without_supervisor(job_id):
                self.assertEqual(self.service.reconcile_startup()["interrupted"], [])
                holder.kill()
                holder.wait(30)
                self.assertEqual(self.service.reconcile_startup()["interrupted"], [job_id])
        finally:
            holder.kill()
            holder.communicate()
        self.assertEqual({row["status"] for row in self.service.list_artifacts(job_id)}, {"not_collected"})

    def test_a_late_collector_adds_nothing_once_the_job_ended(self):
        job_id = self._submit("exit 0")
        (self.project / "report.xml").write_text("report")
        self.repository.transition(job_id, "cancelled")
        with self.assertRaisesRegex(artifacts.ArtifactError, "already ended"):
            artifacts.collect(self.storage, self.repository, job_id, project_root=self.project,
                              declared_paths=("report.xml",))
        self.assertEqual(self.repository.snapshot(job_id)["artifacts"], [])
        self.assertFalse((self.storage.job_dir(job_id) / "artifacts").exists())

    def test_the_total_limit_applies_to_a_failed_job(self):
        with patch("sandbox.jobs.artifacts.MAX_ARTIFACT_TOTAL_BYTES", 8), \
                patch("sandbox.jobs.artifacts.MAX_ARTIFACTS", 2):
            state = self._run("printf report > a; printf report > b; printf r > c; exit 3", paths=("a", "b", "c"))
        self.assertEqual({row["declared_path"]: (row["status"], row["reason"]) for row in state["artifacts"]}, {
            "a": ("available", None), "b": ("not_collected", "artifact total size limit exceeded"),
            "c": ("not_collected", "artifact count limit exceeded")})

    def test_a_job_that_never_ran_lists_what_it_declared(self):
        job_id = self._submit("exit 0")
        self.assertEqual(self.service.list_artifacts(job_id), [])
        self.repository.transition(job_id, "cancelled")
        rows = self.service.list_artifacts(job_id)
        self.assertEqual([(row["declared_path"], row["status"], row["reason"]) for row in rows], [
            (path, "not_collected", "the job ended before this path was collected")
            for path in ("report.xml", "absent.png")])
        # A synthesized row has the recorded rows' columns: no new payload keys.
        recorded = self._run("exit 3")["artifacts"][0]
        self.assertEqual(set(rows[0]), set(recorded))

    def test_a_missing_file_still_fails_a_job_that_exited_zero_and_keeps_the_others(self):
        state = self._run("printf report > report.xml", paths=("absent.png", "report.xml"))
        self.assertEqual((state["lifecycle"], state["termination_reason"]), ("failed", "supervisor_error"))
        self.assertIn("artifact does not exist: absent.png", state["result_json"])
        self._assert_kept(state["job_id"])

    def test_a_successful_job_is_unchanged(self):
        state = self._run("printf report > report.xml", paths=("report.xml",))
        self.assertEqual((state["lifecycle"], len(state["artifacts"])), ("succeeded", 1))
        self.assertEqual(artifacts.fetch_hint(state), "")

    def test_limits_and_a_full_disk_apply_to_a_failed_job_without_changing_its_result(self):
        script = "printf report > report.xml; ln -s report.xml link; exit 3"
        with patch("sandbox.jobs.artifacts.MAX_ARTIFACT_BYTES", 3):
            state = self._run(script, paths=("report.xml", "link"))
        self.assertEqual((state["lifecycle"], state["exit_code"]), ("failed", 3))
        reasons = {row["declared_path"]: (row["status"], row["reason"]) for row in state["artifacts"]}
        self.assertEqual(reasons, {
            "report.xml": ("not_collected", "artifact exceeds size limit: report.xml"),
            "link": ("not_collected", "artifact symlink is not allowed: link")})
        with patch("sandbox.jobs.artifacts._copy_exact", side_effect=OSError(28, "No space", "/private/path")):
            state = self._run("printf report > report.xml; exit 3", paths=("report.xml",))
        self.assertEqual((state["lifecycle"], state["exit_code"]), ("failed", 3))
        self.assertEqual(state["artifacts"][0]["reason"], "artifact could not be copied: ENOSPC")
        self.assertEqual(list((self.storage.job_dir(state["job_id"]) / "artifacts").iterdir()), [])

    def test_a_registry_error_while_collecting_does_not_change_the_result(self):
        with patch.object(JobRepository, "add_artifact", side_effect=RuntimeError("synthetic")):
            state = self._run("printf report > report.xml; exit 3")
        self.assertEqual((state["lifecycle"], state["exit_code"]), ("failed", 3))
        self.assertEqual({row["status"] for row in self.service.list_artifacts(state["job_id"])}, {"not_collected"})

    def test_a_reason_never_shows_a_secret_in_the_declared_path(self):
        secret = "ghp_" + "a1B2c3D4e5" * 4
        state = self._run("exit 3", paths=(f"out/{secret}.txt",))
        self.assertNotIn(secret, state["artifacts"][0]["reason"])

    def test_artifact_list_redacts_unavailable_paths(self):
        secret = "ghp_" + "a1B2c3D4e5" * 4
        recorded = self._run("exit 3", paths=(f"out/{secret}.txt", f"{secret}/token=ab/tail.txt"))["job_id"]
        never_ran = self._submit("exit 0", paths=(f"out/{secret}.txt",))
        self.repository.transition(never_ran, "cancelled")
        for job_id in (recorded, never_ran):
            for as_json in (False, True):
                with self.subTest(job_id=job_id, json=as_json):
                    listing = self._cli(jobs_runtime.cmd_job_artifacts, job_id=job_id, json=as_json)
                    self.assertNotIn(secret, listing)
                    self.assertNotIn("tail.txt", listing)
                    self.assertIn("out/[REDACTED].txt", listing)
        self.assertNotIn(secret, json.dumps(self.repository.snapshot(recorded)["artifacts"]))
        rows = self.service.list_artifacts(recorded)
        self.assertEqual({(row["declared_path"], row["display_name"], row["status"]) for row in rows}, {
            ("out/[REDACTED].txt", "[REDACTED].txt", "missing"),
            ("[REDACTED]/token=[REDACTED]", "token=[REDACTED]", "missing")})
        with self.assertRaisesRegex(RuntimeError, "artifact_unavailable") as raised:
            self.service.get_artifact(recorded, rows[0]["artifact_id"])
        self.assertNotIn(secret, str(raised.exception))

    def test_a_kept_file_hides_a_secret_in_its_name_and_can_still_be_read(self):
        secret = "ghp_" + "a1B2c3D4e5" * 4
        for code in (0, 3):
            with self.subTest(exit_code=code):
                (self.project / f"{secret}.txt").write_text("report")
                job_id = self._run(f"exit {code}", paths=(f"{secret}.txt",))["job_id"]
                # A row an older runtime recorded holds the raw name.
                self.repository.connection.execute(
                    "UPDATE artifacts SET declared_path=?, display_name=? WHERE job_id=?",
                    (f"{secret}.txt", f"{secret}.txt", job_id))
                row, = self.service.list_artifacts(job_id)
                self.assertEqual((row["declared_path"], row["display_name"]), ("[REDACTED].txt",) * 2)
                self.assertEqual(self.service.get_artifact(job_id, row["artifact_id"]), b"report")

    def test_cleanup_expires_the_kept_files_of_a_failed_job(self):
        job_id = self._run("printf report > report.xml; exit 3")["job_id"]
        self.assertIn("artifacts", self.service.cleanup(job_id)["removed"])
        self.assertFalse((self.storage.job_dir(job_id) / "artifacts").exists())
        self.assertEqual({row["declared_path"]: row["status"] for row in self.service.list_artifacts(job_id)},
                         {"report.xml": "expired", "absent.png": "missing"})

    def test_the_failure_summary_says_how_to_fetch_them(self):
        job_id = self._run("printf report > report.xml; exit 3")["job_id"]
        state = self.service.get(job_id)
        summary = JobObserver(lambda _id: state).observe(job_id, budget_seconds=5)
        self.assertIn(f"`sb job-artifacts {job_id}` (1 kept, 1 not available)", summary["next_step"])
        self.assertIn("`sb job-artifact-get JOB ARTIFACT --output-file FILE`", summary["next_step"])
        self.assertIn(f"sb job-artifacts {job_id} --remote R", artifacts.fetch_hint(state, "R"))
        parent = {"job_id": "f" * 32, "lifecycle": "failed", "artifacts": [], "children": [state]}
        self.assertIn(f"sb job-artifacts {job_id}", artifacts.fetch_hint(parent))

    def test_cancelled_before_launch_status_and_wait_link_to_artifacts(self):
        job_id = self._submit("exit 0")
        self.repository.transition(job_id, "cancelled")
        self.assertEqual(self.repository.snapshot(job_id)["artifacts"], [])
        self.assertEqual(len(self.service.list_artifacts(job_id)), 2)
        link = f"`sb job-artifacts {job_id}` (0 kept, 2 not available)"
        self.assertIn(link, self._cli(jobs_runtime.cmd_job_status, job_id=job_id, json=False))
        waited = io.StringIO()
        with patch.object(jobs_runtime, "durable_job_dependencies", return_value={"job_service": self.service}), \
                contextlib.redirect_stdout(waited), self.assertRaises(SystemExit):
            jobs_runtime.cmd_job_status(None, SimpleNamespace(
                remote=None, job_id=job_id, json=False, wait=True, max_seconds=5))
        self.assertIn(link, waited.getvalue())
        parent = {"job_id": "f" * 32, "lifecycle": "cancelled", "artifacts": [],
                  "children": [self.service.get(job_id)]}
        self.assertIn(link, artifacts.fetch_hint(parent))
        nothing_declared = self._submit("exit 0", paths=())
        self.repository.transition(nothing_declared, "cancelled")
        self.assertEqual(artifacts.fetch_hint(self.service.get(nothing_declared)), "")

    def test_a_remote_hint_names_only_what_an_older_server_lists(self):
        job_id = self._submit("exit 0")
        self.repository.transition(job_id, "cancelled")
        # A protocol 41 status reply: the declared paths, and recorded rows only.
        reply = redact_structure(json.loads(json.dumps(self.service.get(job_id))))
        self.assertEqual((reply["artifacts"], len(reply["submission"]["artifact_paths"])), ([], 2))
        summary = JobObserver(lambda _id: reply, remote="R").observe(job_id, budget_seconds=5)
        self.assertEqual(summary["status"], "cancelled")
        self.assertNotIn("job-artifacts", summary["next_step"])
        self.assertEqual(artifacts.fetch_hint(reply, "R"), "")
        reply["artifacts"] = [{"artifact_id": artifacts._artifact_id(job_id, "report.xml"), "status": "available"}]
        self.assertIn(f"`sb job-artifacts {job_id} --remote R` (1 kept, 0 not available)",
                      artifacts.fetch_hint(reply, "R"))

    def _cli(self, command, **args):
        out = io.StringIO()
        with patch.object(jobs_runtime, "durable_job_dependencies", return_value={"job_service": self.service}), \
                contextlib.redirect_stdout(out):
            command(None, SimpleNamespace(remote=None, **args))
        return out.getvalue()

    def test_the_commands_list_and_fetch_a_failed_jobs_files(self):
        job_id = self._run("printf report > report.xml; exit 3")["job_id"]
        listing = self._cli(jobs_runtime.cmd_job_artifacts, job_id=job_id, json=False)
        self.assertRegex(listing, r"(?m)^[0-9a-f]{24} report\.xml 6 bytes$")
        self.assertRegex(listing, r"(?m)^[0-9a-f]{24} absent\.png missing: artifact does not exist: absent\.png$")
        rows = {row["declared_path"]: row["artifact_id"] for row in json.loads(self._cli(
            jobs_runtime.cmd_job_artifacts, job_id=job_id, json=True))["artifacts"]}
        target = self.home / "fetched.xml"
        options = {"job_id": job_id, "json": False, "offset": 0, "max_bytes": 1024, "output_file": str(target)}
        self._cli(jobs_runtime.cmd_job_artifact_get, artifact_id=rows["report.xml"], **options)
        self.assertEqual(target.read_bytes(), b"report")
        with self.assertRaisesRegex(RuntimeError, "artifact_unavailable: absent.png missing"):
            self._cli(jobs_runtime.cmd_job_artifact_get, artifact_id=rows["absent.png"], **options)


if __name__ == "__main__":
    unittest.main()
