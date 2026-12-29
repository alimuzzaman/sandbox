"""Bounded job waits, nested child follow-through and the --source-commit tree check."""

import base64
import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from sandbox.application.job_wait import (
    SHELL_WAIT_SECONDS,
    WAIT_DEFAULT_SECONDS,
    PENDING_EXIT_CODE,
    WAIT_MAX_SECONDS,
    JobObserver,
    ObservationReadError,
    acceptance_unknown,
    clamp_wait_seconds,
    with_wait_command,
    wait_exit_code,
    wait_failure_exit_code,
    wait_for_receipt,
)
from sandbox.jobs.models import JobSubmission, SourceIdentity
from sandbox.transports.remote_jobs import (
    RemoteJobTransport,
    RemoteJobTransportError,
    require_source_commit_matches_tree,
)
from tests.subprocess_support import run_test_process

ROOT = Path(__file__).resolve().parents[1]
PARENT = "a" * 32
CHILD = "b" * 32


class FakeClock:
    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def scripted(reads):
    """A status reader answering from per-job scripts; exceptions are raised."""
    calls = []

    def read(job_id):
        calls.append(job_id)
        script = reads[job_id]
        item = script.pop(0) if len(script) > 1 else script[0]
        if isinstance(item, BaseException):
            raise item
        return dict(item)
    read.calls = calls
    return read


def observer(reads, clock, **kwargs):
    return JobObserver(scripted(reads), remote="vps", interval=1.0, clock=clock,
                       sleep=clock.sleep, **kwargs)


def parent_state(lifecycle="succeeded", children=None, **extra):
    state = {"job_id": PARENT, "lifecycle": lifecycle, "kind": "server-cli",
             "request_id": "req-parent", "target_kind": "local", "remote_name": None,
             "source_commit": "c" * 40, **extra}
    if children is not None:
        state["child_jobs"] = children
    return state


def child_state(lifecycle="succeeded", **extra):
    return {"job_id": CHILD, "lifecycle": lifecycle, "parent_job_id": PARENT,
            "request_id": "nested-1", "target_kind": "local", "remote_name": None,
            "source_commit": "c" * 40, **extra}


CHILD_ENTRY = [{"job_id": CHILD, "lifecycle": "running", "request_id": "nested-1"}]


class BudgetTests(unittest.TestCase):
    def test_wait_budget_defaults_and_clamps(self):
        self.assertEqual(clamp_wait_seconds(None), 300)
        self.assertEqual(clamp_wait_seconds(0), 1)
        self.assertEqual(clamp_wait_seconds(10_000), WAIT_MAX_SECONDS)
        self.assertEqual(WAIT_MAX_SECONDS, 7200)
        self.assertLess(WAIT_DEFAULT_SECONDS, 600)
        self.assertLess(SHELL_WAIT_SECONDS, 600)

    def test_budget_expiry_returns_pending_with_exact_resume_command(self):
        clock = FakeClock()
        summary = observer({PARENT: [{"job_id": PARENT, "lifecycle": "running"}]}, clock).observe(
            PARENT, budget_seconds=5, request_id="req-1")
        self.assertFalse(summary["ok"])
        self.assertEqual(summary["status"], "pending")
        self.assertEqual(summary["request_id"], "req-1")
        self.assertEqual(summary["resume_cmd"],
                         f"sb job-status {PARENT} --remote vps --wait --follow-children")
        self.assertLessEqual(clock.now, 5)


    def test_unchanged_remote_status_backs_off_to_twenty_seconds(self):
        clock, reads = FakeClock(), []

        def read(_job_id):
            reads.append(clock.now)
            return {"job_id": PARENT, "lifecycle": "running"}
        start = clock.now
        JobObserver(read, remote="vps", interval=2.0, clock=clock, sleep=clock.sleep).observe(
            PARENT, budget_seconds=7200)
        gaps = [(at - start, round(later - at, 3)) for at, later in zip(reads, reads[1:])]
        self.assertEqual([gap for _, gap in gaps[:5]], [2, 4, 8, 16, 20])
        self.assertTrue(all(gap == 20 for at, gap in gaps if 30 < at < 7100))
        self.assertLess(len(reads), 365)
        self.assertGreaterEqual(clock.now - start, 7200)

    def test_failed_status_reads_do_not_end_the_wait(self):
        clock = FakeClock()
        lost = ObservationReadError("reset")
        unknown = {"ok": False, "job_id": PARENT, "lifecycle": "unknown"}
        summary = observer({PARENT: [parent_state("running"), *[lost] * 5, *[unknown] * 5,
                                     parent_state()]}, clock).observe(PARENT, budget_seconds=900)
        self.assertEqual((summary["ok"], summary["status"]), (True, "succeeded"))

    def test_status_that_stays_unreadable_ends_at_the_limit_with_the_resume_command(self):
        clock = FakeClock()
        summary = observer({PARENT: [ObservationReadError("reset")]}, clock).observe(
            PARENT, budget_seconds=900)
        self.assertEqual(summary["status"], "observation_unavailable")
        self.assertEqual(wait_failure_exit_code(summary), PENDING_EXIT_CODE)
        self.assertEqual(summary["resume_cmd"],
                         f"sb job-status {PARENT} --remote vps --wait --follow-children")
        self.assertGreaterEqual(clock.now, 890)

    def test_a_settled_read_failure_ends_the_wait_early(self):
        for answer in (ObservationReadError("job not found", settled=True),
                       {"ok": False, "lifecycle": "unknown", "observation_settled": True}):
            with self.subTest(answer=type(answer).__name__):
                clock = FakeClock()
                summary = observer({PARENT: [answer]}, clock).observe(PARENT, budget_seconds=900)
                self.assertEqual(wait_failure_exit_code(summary), PENDING_EXIT_CODE)
                self.assertLess(clock.now, 60)

    def test_remote_status_marks_only_settled_failures(self):
        def status(record, result=None):
            return RemoteJobTransport(
                deploy=lambda *_a, **_k: None, ssh_run=lambda *_a, **_k: result,
                remote_lookup=lambda _name: record).status("vps", PARENT)
        ready = {"provisioned": True}
        missing = SimpleNamespace(returncode=1, stderr="", stdout=json.dumps(
            {"ok": False, "code": "job_not_found", "error": "no such job"}))
        lost = SimpleNamespace(returncode=255, stderr="reset", stdout="")
        self.assertTrue(status(None)["observation_settled"])
        self.assertTrue(status(ready, missing)["observation_settled"])
        self.assertNotIn("observation_settled", status(ready, lost))

    def test_progress_and_a_child_reset_backoff(self):
        clock = FakeClock()
        reads = {PARENT: [parent_state("queued")] * 3
                 + [parent_state("running"), parent_state(children=CHILD_ENTRY)],
                 CHILD: [child_state("running"), child_state()]}
        summary = observer(reads, clock).observe(PARENT, budget_seconds=20,
                                                 follow_children=True)
        self.assertEqual(summary["status"], "succeeded")
        self.assertEqual(clock.sleeps, [1, 2, 4, 1, 1])

    def test_child_does_not_start_a_read_after_parent_uses_the_budget(self):
        clock = FakeClock()
        reads = []

        def read(job_id, *, budget_seconds):
            reads.append((job_id, budget_seconds))
            clock.sleep(budget_seconds)
            return parent_state(children=CHILD_ENTRY)

        summary = JobObserver(read, remote="vps", bounded_reads=True, clock=clock,
                              sleep=clock.sleep).observe(PARENT, budget_seconds=1,
                                                         follow_children=True)
        self.assertEqual(reads, [(PARENT, 1)])
        self.assertEqual((summary["status"], summary["child_job_id"]), ("pending", CHILD))
        self.assertEqual(summary["wait_exit_code"], 75)

    def test_receipts_name_a_foreground_and_a_background_wait(self):
        receipt = {"ok": True, "job_id": PARENT, "deadline": {"seconds": 1800}}
        named = with_wait_command(receipt, "vps")
        self.assertEqual(named["resume_cmd"],
                         f"sb job-status {PARENT} --remote vps --wait --follow-children")
        self.assertEqual(named["background_wait_cmd"],
                         f"sb job-status {PARENT} --remote vps --wait --max-seconds 1800 --follow-children")
        self.assertNotIn("resume_cmd", receipt)
        for command in (named["resume_cmd"], named["background_wait_cmd"]):
            args = ns_parse(command)
            self.assertEqual((args.job_id, args.remote, args.wait), (PARENT, "vps", True))
        long_job = with_wait_command({**receipt, "deadline": {"seconds": 90_000}}, None)
        self.assertIn("--local --wait --max-seconds 7200", long_job["background_wait_cmd"])
        # A job that ends inside the default wait needs one command only.
        self.assertNotIn("background_wait_cmd", with_wait_command(
            {**receipt, "deadline": {"seconds": 60}}, "vps"))
        self.assertEqual(with_wait_command({"ok": False, "job_id": PARENT}, "vps"),
                         {"ok": False, "job_id": PARENT})
        parent = with_wait_command({"ok": True, "parent_job_id": PARENT}, "vps", time_limit=900)
        self.assertIn(PARENT, parent["background_wait_cmd"])


def ns_parse(command):
    import argparse
    import shlex
    from sandbox.commands.jobs_runtime import configure_status_parser
    parser = argparse.ArgumentParser()
    configure_status_parser(parser)
    words = shlex.split(command)
    assert words[:2] == ["sb", "job-status"]
    return parser.parse_args(words[2:])


class AcceptanceUnknownTests(unittest.TestCase):
    def test_lost_acknowledgement_never_claims_a_receipt(self):
        transport = RemoteJobTransport(
            deploy=lambda *_a, **_k: None,
            ssh_run=lambda *_a, **_k: SimpleNamespace(returncode=255, stdout="", stderr="reset"),
            remote_lookup=lambda _name: {"provisioned": True})
        submission = JobSubmission(
            "exec", "/project", "project:remote", "remote", "unit", ("true",), 60,
            SourceIdentity("caller"), remote_name="vps", request_id="req-lost")
        deployed = {"target_path": "/srv/p", "identity": "sha256:id", "commit": "a" * 40,
                    "dirty": False, "dirty_digest": None, "content_digest": "sha256:" + "b" * 64}
        with patch.object(transport, "_prepare_workspace", return_value="/srv/p-unit"):
            with self.assertRaises(RemoteJobTransportError) as caught:
                transport._submit_deployed({"provisioned": True}, deployed, submission)
        detail = caught.exception.detail
        self.assertEqual((detail["acceptance"], detail["request_id"], detail["lookup"]),
                         ("unknown", "req-lost", "failed"))

        from sandbox.application.job_wait import acceptance_unknown_from_error, is_acceptance_unknown
        self.assertTrue(is_acceptance_unknown(caught.exception))
        payload, message = acceptance_unknown_from_error(caught.exception, request_id="req-lost", remote="vps")
        self.assertTrue(message.startswith("acceptance_unknown:"))
        self.assertEqual(payload["status"], "acceptance_unknown")
        self.assertFalse(payload["ok"])
        self.assertIsNone(payload["job_id"])
        self.assertIsNone(payload["resume_cmd"])
        self.assertEqual(payload["request_id"], "req-lost")
        self.assertIn("--request-id req-lost", payload["next_step"])
        self.assertIn("req-lost", payload["lookup_cmd"])
        self.assertIn(payload["lookup_cmd"], message)

    def test_acceptance_unknown_without_request_id_still_refuses_to_claim(self):
        payload = acceptance_unknown(request_id=None, remote="vps")
        self.assertEqual(payload["status"], "acceptance_unknown")
        self.assertIsNone(payload["lookup_cmd"])


class ChildFollowTests(unittest.TestCase):
    def test_parent_success_with_failed_child_is_not_ok(self):
        clock = FakeClock()
        reads = {PARENT: [parent_state(children=CHILD_ENTRY)],
                 CHILD: [child_state("running"),
                         child_state("failed", exit_code=2, termination_reason="exit_nonzero")]}
        summary = observer(reads, clock, read_tail=lambda job_id: f"tail of {job_id}").observe(
            PARENT, budget_seconds=20, follow_children=True)
        self.assertFalse(summary["ok"])
        self.assertEqual(summary["status"], "child_failed")
        self.assertEqual(summary["child_job_id"], CHILD)
        self.assertEqual(summary["child_status"], "failed")
        self.assertEqual(summary["error_code"], "child_job_failed")
        self.assertIn("exit=2", summary["error"])
        self.assertEqual(summary["tail_output"], f"tail of {CHILD}")

    def test_ok_only_after_validated_child_succeeds_and_delivery_is_reported(self):
        clock = FakeClock()
        result = json.dumps({"urls": ["https://site.example"], "panel_url": "https://panel.example",
                             "login_cmd": "sb host login x"})
        reads = {PARENT: [parent_state(children=CHILD_ENTRY)],
                 CHILD: [child_state("succeeded", result_json=result)]}
        summary = observer(reads, clock).observe(PARENT, budget_seconds=20, follow_children=True)
        self.assertTrue(summary["ok"])
        self.assertEqual(summary["child_status"], "succeeded")
        self.assertEqual(summary["urls"], ["https://site.example"])
        self.assertEqual(summary["panel_url"], "https://panel.example")
        self.assertIsNone(summary["resume_cmd"])

    def test_child_still_running_at_budget_is_pending_not_success(self):
        clock = FakeClock()
        reads = {PARENT: [parent_state(children=CHILD_ENTRY)], CHILD: [child_state("running")]}
        summary = observer(reads, clock).observe(PARENT, budget_seconds=3, follow_children=True)
        self.assertEqual(summary["status"], "pending")
        self.assertEqual(summary["child_job_id"], CHILD)
        self.assertIn("--follow-children", summary["resume_cmd"])

    def test_wrong_or_stale_child_lineage_is_rejected(self):
        cases = {
            "parent": child_state(parent_job_id="f" * 32),
            "request": child_state(request_id="nested-other"),
            "target": child_state(target_kind="remote"),
            "source": child_state(source_commit="d" * 40),
        }
        for name, child in cases.items():
            with self.subTest(name):
                clock = FakeClock()
                reads = {PARENT: [parent_state(children=CHILD_ENTRY)], CHILD: [child]}
                summary = observer(reads, clock).observe(PARENT, budget_seconds=5, follow_children=True)
                self.assertFalse(summary["ok"])
                self.assertEqual(summary["error_code"], "child_lineage_invalid")

    def test_a_follow_attempts_apply_may_have_its_own_commit(self):
        from sandbox.application.server_cli import nested_request_id
        attempt = "follow-shop-" + "ab" * 8
        request = nested_request_id(PARENT, attempt + "-apply")
        entry = [{"job_id": CHILD, "lifecycle": "running", "request_id": request}]

        def outcome(parent_request, child, relation=entry):
            clock = FakeClock()
            return observer({PARENT: [parent_state(children=relation, request_id=parent_request)],
                             CHILD: [child]}, clock).observe(
                PARENT, budget_seconds=5, follow_children=True)
        prepared = child_state(request_id=request, source_commit="d" * 40)
        self.assertTrue(outcome(attempt, prepared)["ok"])
        failed = child_state("failed", request_id=request, source_commit="d" * 40)
        self.assertEqual(outcome(attempt, failed)["status"], "child_failed")
        # Any other nested job of the same parent, and any other parent, keep the check.
        other = [{"job_id": CHILD, "lifecycle": "running", "request_id": "nested-1"}]
        self.assertEqual(outcome(attempt, child_state(source_commit="d" * 40), other)["error_code"],
                         "child_lineage_invalid")
        self.assertEqual(outcome("req-parent", prepared)["error_code"], "child_lineage_invalid")

    def test_malformed_child_relation_is_rejected(self):
        clock = FakeClock()
        reads = {PARENT: [parent_state(children=[{"lifecycle": "running"}])]}
        summary = observer(reads, clock).observe(PARENT, budget_seconds=5, follow_children=True)
        self.assertEqual(summary["error_code"], "child_lineage_invalid")

    def test_children_are_ignored_without_follow(self):
        clock = FakeClock()
        reads = {PARENT: [parent_state(children=CHILD_ENTRY)]}
        summary = observer(reads, clock).observe(PARENT, budget_seconds=5)
        self.assertTrue(summary["ok"])
        self.assertIsNone(summary["child_job_id"])


class ReadBlipTests(unittest.TestCase):
    def test_transient_read_failures_are_retried_inside_the_budget(self):
        clock = FakeClock()
        reads = {PARENT: [ObservationReadError("ssh"), {"lifecycle": "unknown", "ok": False},
                          {"job_id": PARENT, "lifecycle": "running"},
                          ObservationReadError("ssh"), {"job_id": PARENT, "lifecycle": "succeeded"}]}
        summary = observer(reads, clock).observe(PARENT, budget_seconds=30, request_id="req-1")
        self.assertTrue(summary["ok"])
        self.assertEqual(summary["status"], "succeeded")
        self.assertEqual(summary["request_id"], "req-1")

    def test_persistent_read_failure_is_observation_unavailable_not_a_resubmit(self):
        clock = FakeClock()
        reads = {PARENT: [ObservationReadError("ssh")]}
        summary = observer(reads, clock).observe(PARENT, budget_seconds=60, request_id="req-1")
        self.assertEqual(summary["status"], "observation_unavailable")
        self.assertEqual(summary["job_id"], PARENT)
        self.assertEqual(summary["request_id"], "req-1")
        self.assertEqual(summary["resume_cmd"],
                         f"sb job-status {PARENT} --remote vps --wait --follow-children")
        self.assertIn("never resubmit", summary["next_step"])
        self.assertLessEqual(clock.now, 60)


class _SourceCommitTreeFixture(unittest.TestCase):
    def git(self, root, *argv):
        result = run_test_process(["git", *argv], cwd=root, capture_output=True, text=True,
                                  env={"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
                                       "GIT_COMMITTER_NAME": "t",
                                       "GIT_COMMITTER_EMAIL": "t@example.invalid"})
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def checkout(self):
        root = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, root, ignore_errors=True)
        self.git(root, "init", "-q")
        Path(root, "a.txt").write_text("one\n")
        self.git(root, "add", "a.txt")
        self.git(root, "-c", "commit.gpgsign=false", "commit", "-qm", "init")
        return root, self.git(root, "rev-parse", "HEAD")

    def submission(self, root, commit):
        return JobSubmission("exec", root, "project:remote", "remote", "unit", ("true",), 60,
                             SourceIdentity("caller", commit), remote_name="vps")

    def unreachable_transport(self):
        fail = lambda *_a, **_k: self.fail("the tree check must refuse before any remote call")
        return RemoteJobTransport(deploy=fail, ssh_run=fail, remote_lookup=fail, readiness=fail)


class SourceCommitTreeTests(_SourceCommitTreeFixture):
    def test_dirty_tree_with_source_commit_fails_before_any_remote_call(self):
        for change in ("tracked", "untracked"):
            with self.subTest(change):
                root, head = self.checkout()
                if change == "tracked":
                    Path(root, "a.txt").write_text("two\n")
                else:
                    Path(root, "new.txt").write_text("new\n")
                with self.assertRaises(RemoteJobTransportError) as caught:
                    self.unreachable_transport().submit(self.submission(root, head))
                self.assertEqual(caught.exception.code, "dirty_tree_conflicts_with_source_commit")
                self.assertFalse(caught.exception.retryable)
                payload = caught.exception.to_payload(remote="vps", operation="exec")
                self.assertEqual(payload["code"], "dirty_tree_conflicts_with_source_commit")

    def test_clean_tree_at_the_named_commit_passes(self):
        root, head = self.checkout()
        require_source_commit_matches_tree(root, head)
        require_source_commit_matches_tree(root, None)

    def test_clean_tree_at_another_commit_is_refused(self):
        root, _head = self.checkout()
        with self.assertRaises(RemoteJobTransportError) as caught:
            require_source_commit_matches_tree(root, "0" * 40)
        self.assertEqual(caught.exception.code, "source_commit_not_checked_out")


class SourceCommitStagingRaceTests(_SourceCommitTreeFixture):
    """HEAD can move between the tree check and the staged upload."""

    def staged(self, commit, dirty_digest=None):
        return {"target_path": "/srv/deploy/src", "identity": "sha256:" + "1" * 64,
                "content_digest": "sha256:" + "2" * 64, "commit": commit,
                "dirty_digest": dirty_digest}

    def racing_transport(self, deployed):
        transport = RemoteJobTransport(
            deploy=lambda *_a, **_k: deployed(), remote_lookup=lambda _name: {},
            ssh_run=lambda *_a, **_k: self.fail("no SSH call may follow a staging race"),
            remote_sb_path=lambda _record: "/fixed/sb")
        transport._execution_remote = lambda _name: {}
        transport._deploy = lambda *_a, **_k: deployed()
        transport._prepare_workspace_waiting = lambda *_a, **_k: self.fail(
            "the workspace must not be prepared for a raced commit")
        return transport

    def test_head_moving_during_staging_is_refused_before_submission(self):
        root, head = self.checkout()

        def deploy_after_head_moved():
            Path(root, "a.txt").write_text("moved\n")
            self.git(root, "-c", "commit.gpgsign=false", "commit", "-qam", "moved")
            return self.staged(self.git(root, "rev-parse", "HEAD"))

        with self.assertRaises(RemoteJobTransportError) as caught:
            self.racing_transport(deploy_after_head_moved).submit(self.submission(root, head))
        self.assertEqual(caught.exception.code, "source_commit_changed_during_staging")
        self.assertFalse(caught.exception.retryable)

    def test_tree_going_dirty_during_staging_is_refused(self):
        root, head = self.checkout()
        transport = self.racing_transport(lambda: self.staged(head, "sha256:" + "3" * 64))
        with self.assertRaises(RemoteJobTransportError) as caught:
            transport.submit(self.submission(root, head))
        self.assertEqual(caught.exception.code, "source_commit_changed_during_staging")

    def test_staged_commit_matching_the_check_proceeds(self):
        root, head = self.checkout()
        transport = self.racing_transport(lambda: self.staged(head))
        transport._prepare_workspace_waiting = lambda *_a, **_k: (_ for _ in ()).throw(
            RuntimeError("reached workspace preparation"))
        with self.assertRaisesRegex(RuntimeError, "reached workspace preparation"):
            transport.submit(self.submission(root, head))


    def test_the_pinned_commit_reaches_the_deploy_so_a_moved_head_is_never_pushed(self):
        root, head = self.checkout()
        received = []

        def deploy(_remote_record, _root, *, pinned_commit=None, push_timeout=None,
                   diverged_fallback=False):
            received.append(pinned_commit)
            # HEAD moves while the deploy runs; the deploy stages the pin.
            Path(root, "a.txt").write_text("moved\n")
            self.git(root, "-c", "commit.gpgsign=false", "commit", "-qam", "moved")
            return self.staged(pinned_commit)

        transport = RemoteJobTransport(
            deploy=deploy, remote_lookup=lambda _name: {},
            ssh_run=lambda *_a, **_k: self.fail("no SSH call in this test"),
            remote_sb_path=lambda _record: "/fixed/sb")
        transport._execution_remote = lambda _name: {}
        transport._prepare_workspace_waiting = lambda *_a, **_k: (_ for _ in ()).throw(
            RuntimeError("reached workspace preparation"))
        with self.assertRaisesRegex(RuntimeError, "reached workspace preparation"):
            transport.submit(self.submission(root, head))
        self.assertEqual(received, [head])
        self.assertNotEqual(self.git(root, "rev-parse", "HEAD"), head)


class WorkspaceBusyRetryDeadlineTests(unittest.TestCase):
    """A busy retry never outlives the pre-acceptance budget."""

    BUSY = json.dumps({"ok": False, "code": "workspace_materialization_busy", "error": "busy",
                       "detail": {"busy_cause": "materialization_lock_held"}})

    def run_with(self, *, budget, first_call_seconds):
        from sandbox.transports import remote_jobs
        clock = FakeClock()
        timeouts = []

        def run(_remote, _text, *, timeout):
            timeouts.append(timeout)
            clock.now += first_call_seconds if len(timeouts) == 1 else 0.1
            return SimpleNamespace(returncode=1, stdout=self.BUSY, stderr="")

        transport = RemoteJobTransport(deploy=lambda *_a, **_k: {}, remote_lookup=lambda _n: {},
                                       ssh_run=lambda *_a, **_k: None,
                                       remote_sb_path=lambda _r: "/fixed/sb")
        transport.workspace_busy_wait_seconds = budget
        transport._run = run
        with patch.object(remote_jobs.time, "monotonic", clock), \
                patch.object(remote_jobs.time, "sleep", clock.sleep), \
                patch.object(remote_jobs.random, "uniform", lambda _a, b: b):
            with self.assertRaises(remote_jobs.RemoteJobWorkspaceBusy):
                transport._prepare_workspace_waiting({}, "/srv/deploy/src", "shared")
        return clock, timeouts

    def test_no_retry_starts_when_the_budget_is_spent(self):
        clock, timeouts = self.run_with(budget=30, first_call_seconds=29.5)
        self.assertEqual(timeouts, [120])
        self.assertLessEqual(clock.now, 30)

    def test_every_retry_timeout_fits_the_remaining_budget(self):
        clock, timeouts = self.run_with(budget=30, first_call_seconds=20)
        self.assertGreater(len(timeouts), 1)
        self.assertEqual(timeouts[0], 120)
        self.assertTrue(all(1 <= value <= 10 for value in timeouts[1:]), timeouts)
        self.assertLessEqual(clock.now, 30 + 0.1 * len(timeouts))


    FOREIGN = json.dumps({"ok": False, "code": "workspace_materialization_failed",
                          "error": "root-owned entry",
                          "detail": {"errno": "EACCES", "owner_uid": 0, "process_uid": 1000}})

    def run_self_heal_retry(self, *, budget, first_call_seconds, step_seconds):
        """First attempt busy; the retry hits a root-owned entry and self-heals."""
        from sandbox.transports import remote_jobs
        clock = FakeClock()
        steps = []

        def run(_remote, text, *, timeout):
            started = clock.now
            steps.append(("repair" if "repair-workspace-ownership" in text else "refresh",
                          timeout, started))
            if len(steps) == 1:
                clock.now += first_call_seconds
                return SimpleNamespace(returncode=1, stdout=self.BUSY, stderr="")
            # Each step may run to its full SSH timeout, never past it.
            clock.now += min(timeout, step_seconds)
            if steps[-1][0] == "repair":
                return SimpleNamespace(returncode=0, stdout="{}", stderr="")
            return SimpleNamespace(returncode=1, stdout=self.FOREIGN, stderr="")

        transport = RemoteJobTransport(deploy=lambda *_a, **_k: {}, remote_lookup=lambda _n: {},
                                       ssh_run=lambda *_a, **_k: None,
                                       remote_sb_path=lambda _r: "/fixed/sb")
        transport.workspace_busy_wait_seconds = budget
        transport._run = run
        with patch.object(remote_jobs.time, "monotonic", clock), \
                patch.object(remote_jobs.time, "sleep", clock.sleep), \
                patch.object(remote_jobs.random, "uniform", lambda _a, b: b):
            with self.assertRaises(remote_jobs.RemoteJobTransportError):
                transport._prepare_workspace_waiting({}, "/srv/deploy/src", "shared")
        return clock, steps

    def test_refresh_repair_and_refresh_share_one_retry_deadline(self):
        clock, steps = self.run_self_heal_retry(budget=30, first_call_seconds=10,
                                                step_seconds=4)
        retry = steps[1:]
        self.assertEqual([name for name, _t, _s in retry], ["refresh", "repair", "refresh"])
        # Every step's timeout is what is left of the one deadline, so the
        # timeouts shrink and each step ends by the deadline.
        for _name, timeout, started in retry:
            self.assertLessEqual(started + timeout, 30 + 1, steps)
        self.assertGreater(retry[0][1], retry[1][1])
        self.assertGreater(retry[1][1], retry[2][1])
        self.assertLessEqual(clock.now, 30)

    def test_self_heal_steps_stop_once_the_shared_deadline_passes(self):
        # Each step runs to its full timeout: with a per-step cap the retry
        # would take three caps; with one shared deadline it stops at it.
        clock, steps = self.run_self_heal_retry(budget=30, first_call_seconds=20,
                                                step_seconds=1_000)
        self.assertEqual([name for name, _t, _s in steps[1:]], ["refresh"])
        self.assertLessEqual(clock.now, 30)


class WaitExitCodeTests(unittest.TestCase):
    def test_pending_is_75_failure_is_1_success_is_0(self):
        cases = {
            "pending": ([{"job_id": PARENT, "lifecycle": "running"}], PENDING_EXIT_CODE),
            "failed": ([{"job_id": PARENT, "lifecycle": "failed", "exit_code": 2}], 1),
            "unavailable": ([ObservationReadError("ssh")], PENDING_EXIT_CODE),
            "succeeded": ([{"job_id": PARENT, "lifecycle": "succeeded"}], 0),
        }
        for name, (script, expected) in cases.items():
            with self.subTest(name):
                summary = observer({PARENT: script}, FakeClock()).observe(PARENT, budget_seconds=3)
                self.assertEqual(wait_exit_code(summary), expected)
                self.assertEqual(summary["wait_exit_code"], expected)
                if expected:
                    self.assertEqual(wait_failure_exit_code(summary), expected)
        self.assertEqual(PENDING_EXIT_CODE, 75)

    def test_job_start_wait_defaults_to_300_seconds_and_honours_an_explicit_timeout(self):
        seen = []

        class Recorder:
            last_state = None

            def observe(self, job_id, *, budget_seconds, **_kwargs):
                seen.append(budget_seconds)
                return {"ok": False, "status": "pending"}

        for value in (None, 45, 9999):
            wait_for_receipt({"job_id": PARENT}, Recorder(), budget_seconds=value,
                             request_id="req-1", announce=False)
        self.assertEqual(seen, [WAIT_DEFAULT_SECONDS, 45, WAIT_MAX_SECONDS])
        self.assertEqual(clamp_wait_seconds(None), 300)

    def test_job_status_wait_exits_75_while_pending_and_1_on_failure(self):
        from sandbox.commands import jobs_runtime

        for lifecycle, expected in (("running", PENDING_EXIT_CODE), ("failed", 1)):
            with self.subTest(lifecycle):
                service = SimpleNamespace(
                    get=lambda _job_id, lc=lifecycle: {"job_id": PARENT, "lifecycle": lc},
                    read_output=lambda *_a, **_k: "")
                args = SimpleNamespace(job_id=PARENT, job_id_option=None, remote=None,
                                       local=True, wait=True, max_seconds=1,
                                       follow_children=False, json=True)
                with patch.object(jobs_runtime, "durable_job_dependencies",
                                  return_value={"job_service": service}), \
                        patch("builtins.print") as printed:
                    with self.assertRaises(SystemExit) as exited:
                        jobs_runtime.cmd_job_status(None, args)
                self.assertEqual(exited.exception.code, expected)
                payload = json.loads(printed.call_args[0][0])
                self.assertEqual(payload["wait_exit_code"], expected)


class HostedWaitBudgetTests(unittest.TestCase):
    def test_relay_pages_share_the_status_deadline_and_never_print_partial_output(self):
        from sandbox.hosting import host_wait

        clock, pages = FakeClock(), []

        def status(job_id, *, budget_seconds):
            self.assertEqual(budget_seconds, SHELL_WAIT_SECONDS)
            clock.sleep(budget_seconds - 1.5)
            return parent_state(job_id=job_id)

        def output(_remote, _job_id, *, budget_seconds, **_options):
            pages.append(budget_seconds)
            clock.sleep(min(budget_seconds, 1))
            return {"data": base64.b64encode(b"partial answer").decode(),
                    "has_more": True, "cursor": str(len(pages))}

        watcher = JobObserver(status, remote="box", clock=clock, sleep=clock.sleep, bounded_reads=True)
        owner = SimpleNamespace(read_output=output)
        out = io.StringIO()
        with patch.object(host_wait.time, "monotonic", clock), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as ended:
            host_wait.finish({"job_id": PARENT}, remote="box", as_json=True, relay=True,
                             observe=lambda _remote: (watcher, owner))
        self.assertEqual(pages, [1.5, .5])
        self.assertEqual(clock.now, SHELL_WAIT_SECONDS)
        self.assertEqual(ended.exception.code, 1)
        result = json.loads(out.getvalue())
        self.assertEqual((result["job_id"], result["error_code"]), (PARENT, "host_result_unavailable"))
        self.assertNotIn("partial answer", out.getvalue())


class CliSurfaceTests(unittest.TestCase):
    def run_sb(self, *argv, home):
        return run_test_process([sys.executable, str(ROOT / "sb"), *argv], cwd=str(ROOT),
                                capture_output=True, text=True, timeout=120,
                                env={"SANDBOX_HOME": home, "SANDBOX_AUTO_UPDATE": "0"})

    def test_help_lists_bounded_wait_flags(self):
        home = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, home, ignore_errors=True)
        start = self.run_sb("job-start", "--help", home=home)
        status = self.run_sb("job-status", "--help", home=home)
        self.assertEqual(start.returncode, 0, start.stderr)
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertIn("--wait-timeout", start.stdout)
        self.assertIn("75", start.stdout)
        self.assertIn("75", status.stdout)
        for flag in ("--wait", "--max-seconds", "--follow-children"):
            self.assertIn(flag, status.stdout)

    def test_remote_receiver_does_not_invent_request_id_for_older_controllers(self):
        # Older controllers (e.g. 63a0dd4, 1de96c31) invoke remote `job-start --local`
        # with transport flags (--execution-policy-json / --source-identity / etc.)
        # and no --request-id, then validate payload["request_id"] == None via
        # require_retained_acceptance(). The server receiver must never mint one.
        from sandbox.commands import jobs_runtime
        from sandbox.jobs.acceptance import require_retained_acceptance, CONTRACT
        home = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, home, ignore_errors=True)
        captured = {}

        class FakeJobService:
            def submit(self, request):
                captured["request_id"] = request.request_id
                return {
                    "ok": True, "status": "accepted", "job_id": PARENT,
                    "acceptance_contract": CONTRACT,
                    "request_id": request.request_id,
                    "request_digest": "c" * 64,
                    "source": {"identity": "sha256:" + "a" * 64, "commit": "b" * 40,
                               "dirty": False, "dirty_digest": None},
                }

        class FakeTargetService:
            def resolve(self, _req):
                return SimpleNamespace(
                    kind="local", target_kind="local", project_root=home, project_identity="proj",
                    workspace_label="default", remote_name=None,
                )

        args = SimpleNamespace(
            local=True, remote=None, project_dir=home, workspace="default",
            exact_project_dir=False, execution_policy_json=None,
            materialization_source_root=None, source_identity="sha256:" + "a" * 64,
            source_commit="b" * 40, source_dirty_digest=None, source_content_digest=None,
            sync_relationship_id=None, sync_generation_id=None, source_access=None,
            request_id=None, kind="exec", timeout=60, profile="exec",
            output_profile=None, cwd_relative=".", command=["true"],
            wait=False, wait_timeout=None, json=True, server_cli=False,
            project_identity="proj",
        )
        with patch.object(jobs_runtime, "durable_job_dependencies",
                          return_value={"job_service": FakeJobService(),
                                        "target_service": FakeTargetService()}), \
                patch("builtins.print") as printed:
            jobs_runtime.cmd_job_start(None, args)
        self.assertIsNone(captured["request_id"])
        payload = json.loads(printed.call_args[0][0])
        self.assertIsNone(payload["request_id"])
        require_retained_acceptance(payload, request_id=None)


if __name__ == "__main__":
    unittest.main()
