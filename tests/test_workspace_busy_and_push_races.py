"""Busy-workspace causes and push ref-lock races (plan task 2.4)."""
from __future__ import annotations

import hashlib
import json
import tempfile
import threading
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from sandbox.application import workspace_service
from sandbox.application.workspace_service import WorkspaceService
from sandbox.core import _remote
from sandbox.transports import remote_jobs
from sandbox.transports.remote_jobs import (
    RemoteJobTransport, RemoteJobTransportError, RemoteJobWorkspaceBusy,
)
from sandbox.workspaces import content
from sandbox.workspaces.checkout import (
    WorkspaceMaterializationError, materialization_lock_name, materialize,
    plan_materialization,
)
from sandbox.workspaces.content import CheckoutAdmissionError, checkout_guard
from sandbox.workspaces.repository import WorkspaceIndexError
from tests.subprocess_support import run_test_process

SHA = "a" * 40
LOCK_STDERR = ("remote: error: cannot lock ref 'refs/heads/master': Unable to create "
               "'/srv/deploy/refs/heads/master.lock': File exists.\n"
               " ! [remote rejected] HEAD -> master (failed to update ref)\n")


# Git words a permanent branch namespace collision as "cannot lock ref" too.
COLLISION_STDERR = (
    "remote: error: cannot lock ref 'refs/heads/topic': 'refs/heads/topic/sub' exists; "
    "cannot create 'refs/heads/topic'\n"
    " ! [remote rejected] HEAD -> topic (failed to update ref)\n",
    "remote: error: cannot lock ref 'refs/heads/topic/sub': 'refs/heads/topic' exists; "
    "cannot create 'refs/heads/topic/sub'\n",
    "error: cannot lock ref 'refs/heads/topic': there is a non-empty directory "
    "'/srv/deploy/refs/heads/topic' blocking reference 'refs/heads/topic'\n",
    "error: cannot lock ref 'refs/heads/topic/sub': unable to resolve reference "
    "'refs/heads/topic/sub': Not a directory\n",
    "error: cannot lock ref 'refs/heads/topic': unable to create directory: Is a directory\n",
    "error: cannot lock ref 'refs/heads/topic': Directory not empty\n",
)


def _done(stdout="", stderr="", code=0):
    return SimpleNamespace(returncode=code, stdout=stdout, stderr=stderr)


class PushRefLockTests(unittest.TestCase):
    def setUp(self):
        for name, value in (("git_ssh_url", "ssh://fixture/deploy"),
                            ("git_ssh_command", "ssh"),
                            ("_ensure_ssh_control_dir", None)):
            patcher = patch.object(_remote, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def push(self, branch="master", **kwargs):
        return _remote.push_commits({}, "/fixture", "/srv/deploy", branch,
                                    resolved_sha=SHA, push_timeout=60, **kwargs)

    def test_three_parallel_pushes_of_one_commit_all_succeed(self):
        ref_lock = threading.Lock()
        calls, lock_failures = [], []

        def fake_run(argv, **kwargs):
            calls.append(argv[-1])
            if not ref_lock.acquire(blocking=False):
                lock_failures.append(argv[-1])
                return _done(stderr=LOCK_STDERR, code=1)
            try:
                threading.Event().wait(0.05)  # receive-pack holds the ref lock
            finally:
                ref_lock.release()
            return _done(stderr="Everything up-to-date\n")

        results, errors = [], []
        barrier = threading.Barrier(3)

        def worker():
            barrier.wait()
            try:
                results.append(self.push())
            except Exception as exc:  # noqa: BLE001 - recorded for the assertion
                errors.append(exc)

        with patch.object(_remote.subprocess, "run", side_effect=fake_run):
            threads = [threading.Thread(target=worker) for _ in range(3)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(30)
        self.assertEqual(errors, [])
        self.assertEqual(results, [SHA] * 3)
        # Contention happened and every racer recovered on the same branch.
        self.assertTrue(lock_failures)
        self.assertEqual(set(calls), {f"{SHA}:refs/heads/master"})

    def test_non_lock_failure_is_not_retried(self):
        denied = _done(stderr="git@fixture: Permission denied (publickey).\n"
                              "fatal: Could not read from remote repository.\n", code=128)
        with patch.object(_remote.subprocess, "run", return_value=denied) as run, \
                patch.object(_remote.time, "sleep") as sleep:
            with self.assertRaises(RuntimeError) as raised:
                self.push()
        self.assertEqual(run.call_count, 1)
        sleep.assert_not_called()
        self.assertIn("git push to remote failed", str(raised.exception))

    def test_non_fast_forward_still_raises_diverged_without_retry(self):
        rejected = _done(stderr=" ! [rejected] master -> master (non-fast-forward)\n", code=1)
        with patch.object(_remote.subprocess, "run", return_value=rejected) as run:
            with self.assertRaises(_remote.RemoteBranchDiverged):
                self.push()
        self.assertEqual(run.call_count, 1)

    def test_persistent_branch_lock_falls_back_to_immutable_sha_ref(self):
        def fake_run(argv, **kwargs):
            if argv[-1].endswith(":refs/heads/master"):
                return _done(stderr=LOCK_STDERR, code=1)
            return _done()

        with patch.object(_remote.subprocess, "run", side_effect=fake_run) as run, \
                patch.object(_remote.time, "sleep"):
            self.assertEqual(self.push(allow_detached=True, fallback_to_sha_ref=True), SHA)
        specs = [call.args[0][-1] for call in run.call_args_list]
        self.assertEqual(specs[:-1], [f"{SHA}:refs/heads/master"] * _remote._PUSH_REF_LOCK_ATTEMPTS)
        self.assertEqual(specs[-1], f"{SHA}:refs/heads/sandbox-source-{SHA}")

    def test_allow_detached_alone_never_turns_a_branch_push_into_a_sha_ref(self):
        with patch.object(_remote.subprocess, "run",
                          return_value=_done(stderr=LOCK_STDERR, code=1)) as run, \
                patch.object(_remote.time, "sleep"):
            with self.assertRaises(RuntimeError):
                self.push(allow_detached=True)
        specs = {call.args[0][-1] for call in run.call_args_list}
        self.assertEqual(specs, {f"{SHA}:refs/heads/master"})
        self.assertEqual(run.call_count, _remote._PUSH_REF_LOCK_ATTEMPTS)

    def test_namespace_collision_is_not_contention(self):
        for stderr in COLLISION_STDERR:
            with self.subTest(stderr=stderr):
                self.assertFalse(_remote._is_ref_lock_contention(_done(stderr=stderr, code=1)))
        self.assertTrue(_remote._is_ref_lock_contention(_done(stderr=LOCK_STDERR, code=1)))

    def test_namespace_collision_fails_at_once_without_retry_or_fallback(self):
        for stderr in COLLISION_STDERR:
            with self.subTest(stderr=stderr), \
                    patch.object(_remote.subprocess, "run",
                                 return_value=_done(stderr=stderr, code=1)) as run, \
                    patch.object(_remote.time, "sleep") as sleep:
                with self.assertRaises(RuntimeError) as raised:
                    self.push(branch="topic", allow_detached=True, fallback_to_sha_ref=True)
                self.assertEqual(run.call_count, 1)
                self.assertEqual(run.call_args.args[0][-1], f"{SHA}:refs/heads/topic")
                sleep.assert_not_called()
                self.assertNotIsInstance(raised.exception, _remote.RemoteBranchDiverged)
                self.assertIn("git push to remote failed", str(raised.exception))

    def test_persistent_lock_without_detached_permission_fails_bounded(self):
        with patch.object(_remote.subprocess, "run",
                          return_value=_done(stderr=LOCK_STDERR, code=1)) as run, \
                patch.object(_remote.time, "sleep"):
            with self.assertRaises(RuntimeError) as raised:
                self.push()
        self.assertEqual(run.call_count, _remote._PUSH_REF_LOCK_ATTEMPTS)
        self.assertNotIsInstance(raised.exception, _remote.RemoteBranchDiverged)

    def test_immutable_ref_race_retries_on_reference_already_exists(self):
        outcomes = iter([
            _done(stderr="error: cannot lock ref 'refs/heads/sandbox-source-x': "
                         "reference already exists\n", code=1),
            _done(stderr="Everything up-to-date\n"),
        ])
        with patch.object(_remote.subprocess, "run", side_effect=lambda *a, **k: next(outcomes)) as run, \
                patch.object(_remote.time, "sleep"):
            self.assertEqual(self.push(branch=None, allow_detached=True), SHA)
        self.assertEqual(run.call_count, 2)


class DeploySourceFallbackTests(unittest.TestCase):
    """``deploy_exact_working_tree`` grants the SHA-ref fallback only with ``diverged_fallback``."""

    def _deploy(self, **kwargs):
        calls = []

        def fake_push(*args, **options):
            calls.append((args, options))
            raise RuntimeError("stop after the push")

        with tempfile.TemporaryDirectory() as root, \
                patch.object(_remote, "resolve_source_ref", return_value=SHA), \
                patch.object(_remote, "snapshot_dirty_overlay", return_value={}), \
                patch.object(_remote, "remote_network_capacity_admission",
                             return_value={"ok": True}), \
                patch.object(_remote, "ensure_deploy_repo", return_value="/srv/deploy"), \
                patch.object(_remote, "push_commits", side_effect=fake_push):
            with self.assertRaisesRegex(RuntimeError, "stop after the push"):
                _remote.deploy_exact_working_tree({}, root, source_ref="HEAD", **kwargs)
        return calls[0][1]

    def test_default_deploy_keeps_the_strict_branch_push(self):
        options = self._deploy()
        self.assertIs(options["fallback_to_sha_ref"], False)

    def test_job_deploy_opts_into_the_sha_ref_fallback(self):
        options = self._deploy(diverged_fallback=True)
        self.assertIs(options["fallback_to_sha_ref"], True)


class PinnedCommitPushTests(unittest.TestCase):
    """``--source-commit`` publishes the pinned commit object, never a moved HEAD."""

    def setUp(self):
        for name, value in (("git_ssh_url", "ssh://fixture/deploy"),
                            ("git_ssh_command", "ssh"),
                            ("_ensure_ssh_control_dir", None)):
            patcher = patch.object(_remote, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def git(self, root, *argv):
        result = run_test_process(["git", *argv], cwd=root, capture_output=True, text=True,
                                  env={"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
                                       "GIT_COMMITTER_NAME": "t",
                                       "GIT_COMMITTER_EMAIL": "t@example.invalid"})
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def moved_checkout(self):
        """A checkout whose HEAD moved past the pinned commit."""
        root = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, root, ignore_errors=True)
        self.git(root, "init", "-q")
        Path(root, "a.txt").write_text("one\n")
        self.git(root, "add", "a.txt")
        self.git(root, "-c", "commit.gpgsign=false", "commit", "-qm", "pinned")
        pinned = self.git(root, "rev-parse", "HEAD")
        Path(root, "a.txt").write_text("moved\n")
        self.git(root, "-c", "commit.gpgsign=false", "commit", "-qam", "moved")
        moved = self.git(root, "rev-parse", "HEAD")
        self.assertNotEqual(pinned, moved)
        return root, pinned, moved

    def push_recording(self, root, branch, **kwargs):
        real_run = _remote.subprocess.run
        calls = []

        def fake_run(argv, **options):
            calls.append(list(argv))
            if argv[:2] == ["git", "push"]:
                return _done()
            return real_run(argv, **options)

        with patch.object(_remote.subprocess, "run", side_effect=fake_run):
            result = _remote.push_commits({}, root, "/srv/deploy", branch,
                                          push_timeout=60, allow_detached=True, **kwargs)
        return result, calls

    def test_pinned_commit_is_pushed_by_sha_even_after_head_moved(self):
        root, pinned, moved = self.moved_checkout()
        for branch in ("master", None):
            with self.subTest(branch=branch):
                result, calls = self.push_recording(
                    root, branch, pinned_commit=pinned, fallback_to_sha_ref=True)
                self.assertEqual(result, pinned)
                pushes = [argv[-1] for argv in calls if argv[:2] == ["git", "push"]]
                self.assertEqual(pushes, [f"{pinned}:refs/heads/sandbox-source-{pinned}"])
                self.assertFalse(any(moved in " ".join(argv) for argv in calls))
                self.assertFalse(any(argv[:3] == ["git", "rev-parse", "HEAD"] for argv in calls))

    def test_pinned_commit_missing_locally_is_refused_before_any_push(self):
        root, _pinned, _moved = self.moved_checkout()
        with self.assertRaisesRegex(RuntimeError, "not present"):
            self.push_recording(root, "master", pinned_commit="0" * 40)

    def test_deploy_hands_the_pin_to_the_push_and_skips_the_dirty_overlay(self):
        root, pinned, _moved = self.moved_checkout()
        Path(root, "a.txt").write_text("dirty after the check\n")
        pushes, updates = [], []

        def fake_push(_remote_record, _root, _target, branch, **options):
            pushes.append((branch, options))
            return options["pinned_commit"]

        def fake_update(_remote_record, _target, sha, **options):
            updates.append((sha, options))
            options["content_receipt"]["content_digest"] = "sha256:" + "2" * 64
            return 0

        with patch.object(_remote, "remote_network_capacity_admission",
                          return_value={"ok": True}), \
                patch.object(_remote, "ensure_deploy_repo", return_value="/srv/deploy"), \
                patch.object(_remote, "capture_uncommitted",
                             side_effect=AssertionError("a pinned deploy uploads no overlay")), \
                patch.object(_remote, "push_commits", side_effect=fake_push), \
                patch.object(_remote, "update_target_to", side_effect=fake_update):
            deployed = _remote.deploy_exact_working_tree(
                {}, root, diverged_fallback=True, pinned_commit=pinned)
        self.assertEqual(pushes[0][0], None)
        self.assertEqual(pushes[0][1]["pinned_commit"], pinned)
        self.assertEqual(updates[0][0], pinned)
        self.assertIsNone(updates[0][1]["project_root"])
        self.assertEqual(deployed["commit"], pinned)
        self.assertIs(deployed["dirty"], False)
        # The transport's post-staging check accepts this receipt as clean.
        from sandbox.services.source_fingerprint import source_has_changes
        self.assertFalse(source_has_changes(deployed["dirty_digest"]))

    def test_pinned_commit_and_source_ref_cannot_be_combined(self):
        with self.assertRaises(ValueError):
            _remote.deploy_exact_working_tree({}, "/fixture", source_ref="HEAD",
                                              pinned_commit=SHA)


class CheckoutBusyCauseTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.source = self.root / "deployed"
        self.source.mkdir()
        (self.source / "version.txt").write_text("A")
        self.workspace = self.root / "deployed-workspace"

    def plan(self):
        return plan_materialization(self.source, self.workspace, workspace_label="shared")

    def refusal(self, *, rows=()):
        with patch.object(content, "active_checkout_rows", return_value=list(rows)):
            with self.assertRaises(WorkspaceMaterializationError) as raised:
                materialize(self.plan())
        self.assertEqual(raised.exception.code, "workspace_materialization_busy")
        return raised.exception.detail

    def test_held_admission_guard_reports_checkout_guard_held(self):
        held, release = threading.Event(), threading.Event()

        def holder():
            with checkout_guard(self.workspace):
                held.set()
                release.wait(5)

        thread = threading.Thread(target=holder)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(release.set)
        self.assertTrue(held.wait(5))
        self.assertEqual(self.refusal(), {"busy_cause": "checkout_guard_held"})

    def test_admitted_job_reports_its_registry_job_id(self):
        row = {"job_id": "job-20261206-abc", "request_id": "other", "project_identity": "p",
               "source_identity": "s", "submission_json": json.dumps({"source": {}})}
        self.assertEqual(self.refusal(rows=[row]), {
            "busy_cause": "active_job_owns_workspace", "holder_job_id": "job-20261206-abc"})

    def test_admitted_job_without_a_valid_id_names_no_holder(self):
        row = {"job_id": "../not an id", "request_id": "other", "project_identity": "p",
               "source_identity": "s", "submission_json": "{}"}
        self.assertEqual(self.refusal(rows=[row]), {"busy_cause": "active_job_owns_workspace"})

    def test_held_materialization_lock_reports_materialization_lock_held(self):
        (self.root / materialization_lock_name(self.source)).mkdir()
        self.assertEqual(self.refusal(), {"busy_cause": "materialization_lock_held"})


class RestoreBusyCauseTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        original = self.root / "original"
        original.mkdir()
        (original / "file.txt").write_text("x")
        self.artifact = self.root / "artifact.tar.gz"
        fake_usage = SimpleNamespace(total=100 * 1024**3, used=10 * 1024**3, free=90 * 1024**3)
        disk_patch = patch.object(workspace_service.shutil, "disk_usage", return_value=fake_usage)
        disk_patch.start()
        self.addCleanup(disk_patch.stop)
        self.digest, self.size = workspace_service._archive_checkout(original, self.artifact)
        self.checkout = self.root / "checkout"

    def restore(self, publication):
        with patch.object(content, "managed_checkout_publication", publication):
            with self.assertRaises(WorkspaceIndexError) as raised:
                workspace_service._restore_checkout(
                    self.artifact, self.digest, self.size, self.checkout)
        self.assertEqual(raised.exception.code, "workspace_materialization_busy")
        return raised.exception.details

    def test_checkout_appearing_during_publication_is_a_restore_race(self):
        @contextmanager
        def racing(root):
            Path(root).mkdir()
            yield

        self.assertEqual(self.restore(racing), {"busy_cause": "restore_publication_race"})

    def test_host_cleanup_guard_is_checkout_guard_held(self):
        @contextmanager
        def guarded(root):
            raise CheckoutAdmissionError("checkout_admission_busy")
            yield  # pragma: no cover

        self.assertEqual(self.restore(guarded), {"busy_cause": "checkout_guard_held"})

    def test_ci_restore_over_admitted_job_names_the_holder(self):
        deploy = self.root / "deploy-src"
        deploy.mkdir()
        service = WorkspaceService(target_service=None, deployment_root=deploy)
        submission = SimpleNamespace(kind="ci", materialization_source_root=str(deploy / "src"),
                                     project_root=str(deploy / "src-ci"))
        rows = [{"job_id": "job-holder-1"}]
        with patch.object(content, "active_checkout_rows", return_value=rows):
            with self.assertRaises(WorkspaceIndexError) as raised:
                service._materialize_ci_checkout(submission, restore_authority={})
        self.assertEqual(raised.exception.code, "workspace_materialization_busy")
        self.assertEqual(raised.exception.details, {
            "busy_cause": "active_job_owns_workspace", "holder_job_id": "job-holder-1"})


def _busy_stdout(cause=None, holder=None):
    detail = {}
    if cause is not None:
        detail["busy_cause"] = cause
    if holder is not None:
        detail["holder_job_id"] = holder
    return json.dumps({"ok": False, "code": "workspace_materialization_busy",
                       "error": "busy", **({"detail": detail} if detail else {})})


class TransportWorkspaceBusyTests(unittest.TestCase):
    def transport(self, outcomes, *, wait=30.0):
        transport = RemoteJobTransport(
            deploy=lambda *a, **k: {}, remote_lookup=lambda name: {},
            ssh_run=lambda *a, **k: _done(), remote_sb_path=lambda record: "/fixed/sb")
        transport.workspace_busy_wait_seconds = wait
        results = iter(outcomes)
        self.calls = 0

        def run(remote, text, **kwargs):
            self.calls += 1
            return next(results)

        transport._run = run
        return transport

    def prepare(self, transport):
        return transport._prepare_workspace_waiting({}, "/srv/deploy/src", "shared")

    def test_each_cause_is_a_typed_non_transport_refusal(self):
        for cause in ("checkout_guard_held", "active_job_owns_workspace",
                      "materialization_lock_held", "restore_publication_race"):
            with self.subTest(cause=cause):
                holder = "job-77" if cause == "active_job_owns_workspace" else None
                transport = self.transport([_done(_busy_stdout(cause, holder), code=1)], wait=0)
                with self.assertRaises(RemoteJobWorkspaceBusy) as raised:
                    self.prepare(transport)
                error = raised.exception
                self.assertEqual(error.busy_cause, cause)
                self.assertEqual(error.holder_job_id, holder)
                payload = error.to_payload(remote="box", operation="exec")
                self.assertEqual(payload["code"], "workspace_busy")
                self.assertNotEqual(payload["code"], RemoteJobTransportError.code)
                self.assertTrue(payload["retryable"])
                self.assertEqual(payload["detail"]["busy_cause"], cause)
                if holder:
                    self.assertEqual(payload["detail"]["holder_job_id"], holder)
                else:
                    self.assertNotIn("holder_job_id", payload["detail"])

    def test_transient_lock_conflict_is_waited_out_within_the_bound(self):
        transport = self.transport([
            _done(_busy_stdout("materialization_lock_held"), code=1),
            _done(_busy_stdout("checkout_guard_held"), code=1),
            _done("{}"),
        ])
        with patch.object(remote_jobs.time, "sleep") as sleep:
            self.assertEqual(self.prepare(transport),
                             "/srv/deploy/src-workspace-" + hashlib.sha256(
                                 b"shared").hexdigest()[:14])
        self.assertEqual(self.calls, 3)
        self.assertEqual(sleep.call_count, 2)

    def test_active_job_owner_is_never_waited_on(self):
        transport = self.transport([_done(_busy_stdout("active_job_owns_workspace", "job-9"), code=1)])
        with patch.object(remote_jobs.time, "sleep") as sleep:
            with self.assertRaises(RemoteJobWorkspaceBusy) as raised:
                self.prepare(transport)
        self.assertEqual(self.calls, 1)
        sleep.assert_not_called()
        self.assertEqual(raised.exception.holder_job_id, "job-9")

    def test_bare_busy_code_from_an_older_runtime_is_not_waited_on(self):
        transport = self.transport([_done(_busy_stdout(), code=1)])
        with patch.object(remote_jobs.time, "sleep") as sleep:
            with self.assertRaises(RemoteJobWorkspaceBusy) as raised:
                self.prepare(transport)
        self.assertEqual(self.calls, 1)
        sleep.assert_not_called()
        self.assertIsNone(raised.exception.busy_cause)

    def test_unknown_cause_and_malformed_holder_are_dropped(self):
        transport = self.transport([_done(_busy_stdout("made_up", "bad id!"), code=1)])
        with self.assertRaises(RemoteJobWorkspaceBusy) as raised:
            self.prepare(transport)
        self.assertIsNone(raised.exception.busy_cause)
        self.assertIsNone(raised.exception.holder_job_id)
        self.assertEqual(raised.exception.detail, {"code": "workspace_materialization_busy"})

    def test_transient_wait_stops_at_its_bound(self):
        busy = _done(_busy_stdout("materialization_lock_held"), code=1)
        transport = self.transport([busy] * 50, wait=0.3)
        clock = iter(range(0, 1000))
        with patch.object(remote_jobs.time, "monotonic", side_effect=lambda: next(clock) * 0.1), \
                patch.object(remote_jobs.time, "sleep"):
            with self.assertRaises(RemoteJobWorkspaceBusy):
                self.prepare(transport)
        self.assertLess(self.calls, 50)



class _Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class BusyRetryTimeoutTests(unittest.TestCase):
    """A capped busy retry never hides the busy cause behind an SSH timeout."""

    GUARD = _busy_stdout("checkout_guard_held", "job-holder-7")

    def run_with(self, outcomes, *, budget=30.0):
        """Drive the real _run: each outcome is (seconds, result-or-exception)."""
        clock = _Clock()
        self.timeouts = []
        steps = iter(outcomes)

        def ssh_run(_remote, _command, *, timeout):
            self.timeouts.append(timeout)
            seconds, outcome = next(steps)
            clock.now += seconds
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome

        transport = RemoteJobTransport(
            deploy=lambda *a, **k: {}, remote_lookup=lambda name: {},
            ssh_run=ssh_run, remote_sb_path=lambda record: "/fixed/sb")
        transport.workspace_busy_wait_seconds = budget
        with patch.object(remote_jobs.time, "monotonic", clock), \
                patch.object(remote_jobs.time, "sleep", clock.sleep), \
                patch.object(remote_jobs.random, "uniform", lambda _a, b: b):
            with self.assertRaises(RemoteJobTransportError) as raised:
                transport._prepare_workspace_waiting({}, "/srv/deploy/src", "shared")
        return raised.exception

    def test_default_minimum_retry_window_is_at_least_ten_seconds(self):
        transport = RemoteJobTransport(
            deploy=lambda *a, **k: {}, remote_lookup=lambda name: {},
            ssh_run=lambda *a, **k: _done(), remote_sb_path=lambda record: "/fixed/sb")
        self.assertGreaterEqual(transport._busy_min_retry_seconds, 10.0)

    def test_no_retry_starts_with_less_than_the_minimum_window_left(self):
        # The first attempt leaves 9 seconds: a retry would get a sub-viable
        # SSH timeout, so the busy refusal is returned at once instead.
        error = self.run_with([(21.0, _done(self.GUARD, code=1))])
        self.assertIsInstance(error, RemoteJobWorkspaceBusy)
        self.assertEqual(error.busy_cause, "checkout_guard_held")
        self.assertEqual(error.holder_job_id, "job-holder-7")
        self.assertEqual(self.timeouts, [120])

    def test_retry_timeout_reports_the_busy_refusal_it_was_retrying(self):
        expired = remote_jobs.subprocess.TimeoutExpired(cmd="ssh box", timeout=10)
        error = self.run_with([(15.0, _done(self.GUARD, code=1)), (10.0, expired)])
        self.assertIsInstance(error, RemoteJobWorkspaceBusy)
        self.assertEqual(error.busy_cause, "checkout_guard_held")
        self.assertEqual(error.holder_job_id, "job-holder-7")
        payload = error.to_payload(remote="box", operation="exec")
        self.assertEqual(payload["code"], "workspace_busy")
        self.assertEqual(payload["detail"]["busy_cause"], "checkout_guard_held")
        self.assertIsInstance(error.__cause__, remote_jobs.RemoteSshTimeout)
        self.assertEqual(len(self.timeouts), 2)
        self.assertGreaterEqual(self.timeouts[1], 10)

    def test_first_attempt_timeout_is_still_an_ssh_timeout(self):
        expired = remote_jobs.subprocess.TimeoutExpired(cmd="ssh box", timeout=120)
        error = self.run_with([(120.0, expired)])
        self.assertNotIsInstance(error, RemoteJobWorkspaceBusy)
        self.assertEqual(error.code, "remote_ssh_timeout")
        self.assertEqual(self.timeouts, [120])


if __name__ == "__main__":
    unittest.main()
