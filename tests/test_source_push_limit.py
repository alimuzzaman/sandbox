"""Source pushes: their time limit, what a timeout says, and dirty-checkout refusals.

The "remote" is a bare repository in a temporary folder; no server is contacted.
"""
from __future__ import annotations

import io
import json
import os
import tempfile
import types
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from sandbox.commands import ci as ci_cmd
from sandbox.commands import deploy as deploy_cmd
from sandbox.commands import hosting as hosting_cmd
from sandbox.commands.jobs_runtime import _refuse_non_git_source
from sandbox.core import _remote
from sandbox.hosting import server_cli_target
from sandbox.jobs.models import JobSubmission, SourceIdentity
from sandbox.jobs.owner_evidence import current_job_remaining_seconds
from sandbox.jobs.registry import JobRepository
from sandbox.transports.remote_jobs import (
    RemoteJobSourceCommitConflict, RemoteJobSourcePushTimeout, RemoteJobTransport,
    require_source_commit_matches_tree)
from tests.subprocess_support import run_test_process
from tests.test_hosting import _HostingOwnerFixture, _public_acme_manifest


def _git(root, *argv):
    return run_test_process(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *argv],
                            cwd=str(root), capture_output=True, text=True, check=True).stdout.strip()


def _checkout(case) -> Path:
    root = Path(case.enterContext(tempfile.TemporaryDirectory(prefix="push-limit-"))).resolve()
    work = root / "work"
    work.mkdir()
    _git(work, "init", "-q", "-b", "main")
    (work / "a.txt").write_text("a\n")
    _git(work, "add", ".")
    _git(work, "commit", "-qm", "one")
    _git(root, "init", "-q", "--bare", "target.git")
    return work


class MeteredPushTests(unittest.TestCase):
    def setUp(self):
        self.work = _checkout(self)
        self.target = self.work.parent / "target.git"
        self.enterContext(patch.object(_remote, "git_ssh_url", return_value=str(self.target)))
        self.enterContext(patch.object(_remote, "git_ssh_command", return_value="false"))
        self.enterContext(patch.object(_remote, "RUNTIME_DIR", self.work.parent / "runtime"))

    def _hook(self, text):
        hook = self.target / "hooks" / "pre-receive"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text("#!/bin/sh\n" + text)
        hook.chmod(0o755)

    def _push(self, **kwargs):
        return _remote.push_commits({"ssh": "u@h"}, self.work, "/srv/x", "main", **kwargs)

    def test_a_quick_push_prints_nothing(self):
        err, out = io.StringIO(), io.StringIO()
        with redirect_stderr(err), redirect_stdout(out):
            sha = self._push()
        self.assertEqual(_git(self.target, "rev-parse", "main"), sha)
        self.assertEqual((out.getvalue(), err.getvalue()), ("", ""))

    def test_a_timeout_names_the_limit_and_what_was_sent(self):
        self._hook("sleep 4\n")
        with self.assertRaises(_remote.RemotePushTimeout) as raised:
            self._push(push_timeout=1)
        error = raised.exception
        self.assertEqual(error.timeout_seconds, 1)
        self.assertTrue(error.sent.startswith("100% of the objects"), error.sent)
        self.assertIn("timed out after 1 seconds; Git had sent 100% of the objects", str(error))
        self.assertNotIn(str(self.target), str(error))

    def test_push_timeout_after_remote_ref_update_preserves_unknown_completion(self):
        """The server can hold the commit already: say so, and try nothing else."""
        hook = self.target / "hooks" / "post-receive"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text("#!/bin/sh\nsleep 4\n")
        hook.chmod(0o755)
        real, pushes = _remote._run_metered_push, []

        def run(argv, **kwargs):
            pushes.append(argv)
            return real(argv, **kwargs)

        with patch.object(_remote, "_run_metered_push", run), \
                self.assertRaises(_remote.RemotePushTimeout) as raised:
            self._push(push_timeout=2)
        self.assertEqual(len(pushes), 1)
        self.assertEqual(_git(self.target, "rev-parse", "main"), _git(self.work, "rev-parse", "HEAD"))
        self.assertIn("inspect the remote deployment state before retrying", str(raised.exception))

    def test_an_upload_that_lands_after_its_timeout_changes_no_file_of_the_checkout(self):
        """Decision 0032: a hosted site runs from the files, which only the reset changes."""
        self.target = self.work.parent / "checkout"
        _git(self.work.parent, "clone", "-q", str(self.work), str(self.target))
        # As `_ensure_host_source` makes it; the deployed branch itself is checked out.
        _git(self.target, "config", "receive.denyCurrentBranch", "updateInstead")
        self.enterContext(patch.object(_remote, "git_ssh_url", return_value=str(self.target)))
        (self.work / "a.txt").write_text("new\n")
        _git(self.work, "commit", "-qam", "two")
        hook = self.target / ".git" / "hooks" / "post-receive"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text("#!/bin/sh\nsleep 4\n")
        hook.chmod(0o755)
        with self.assertRaises(_remote.RemotePushTimeout):
            self._push(push_timeout=2)
        self.assertEqual(_git(self.target, "rev-parse", "main"), _git(self.work, "rev-parse", "HEAD"))
        self.assertEqual((self.target / "a.txt").read_text(), "a\n")

    def test_push_session_setup_spends_the_push_deadline(self):
        """Opening the connection is part of the one budget, not extra time."""
        clock, given, limits = [100.0], [], []

        @contextmanager
        def session(_remote_record, *, deadline=None, **_kwargs):
            given.append(deadline)
            clock[0] += self.setup
            yield {"multiplex": False}

        def run(_argv, *, timeout, **_kwargs):
            limits.append(timeout)
            return types.SimpleNamespace(returncode=0, stdout="", stderr="")

        with patch.object(_remote, "_ssh_session", session), patch.object(_remote, "_run_metered_push", run), \
                patch.object(_remote.time, "monotonic", lambda: clock[0]):
            self.setup = 25
            self._push(push_timeout=60)
            self.assertEqual((given[-1], limits), (160.0, [35]))
            self.setup = 60
            with self.assertRaises(_remote.RemotePushTimeout):
                self._push(push_timeout=60)
        self.assertEqual(limits, [35])

    def test_a_long_push_reports_a_few_lines_and_keeps_stdout_clean(self):
        self._hook("sleep 1.5\n")
        err, out = io.StringIO(), io.StringIO()
        with patch.object(_remote, "_PUSH_PROGRESS_FIRST_SECONDS", 0.2), \
                redirect_stderr(err), redirect_stdout(out):
            self._push(push_timeout=60)
        lines = err.getvalue().splitlines()
        self.assertTrue(1 <= len(lines) <= 5, lines)  # Doubling: 0.2, 0.4, 0.8, 1.6 s.
        self.assertTrue(all(line.startswith("[Sandbox] source push: ") for line in lines), lines)
        self.assertIn("limit 60s", lines[-1])
        self.assertEqual(out.getvalue(), "")

    def test_a_refused_push_shows_the_reason_and_not_the_meter(self):
        self._hook("echo no space for you >&2\nexit 1\n")
        with self.assertRaises(_remote.RemotePushFailed) as raised:
            self._push()
        self.assertIn("no space for you", str(raised.exception))
        self.assertNotIn("Writing objects", str(raised.exception))

    def test_the_meter_text_is_read_from_its_last_line(self):
        log = ("Writing objects:   1% (1/100)\rWriting objects:  45% (45/100), 3.21 MiB | 240.00 KiB/s\r"
               "Writing objects:  46% (46/100), 3.30 MiB | 240.00 KiB/s\r")
        self.assertEqual(_remote._push_sent(log), "46% of the objects, 3.30 MiB")
        self.assertIsNone(_remote._push_sent("Compressing objects:  10% (1/10)\r"))


class JobDeadlineLimitTests(unittest.TestCase):
    def setUp(self):
        self.runtime = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.path = self.runtime / "jobs" / "registry.sqlite3"
        self.jobs = JobRepository(self.path)
        self.addCleanup(self.jobs.close)
        self.enterContext(patch.object(_remote, "RUNTIME_DIR", self.runtime))

    def _job(self, deadline, *, run=True):
        row, _ = self.jobs.accept(JobSubmission(
            "exec", str(self.runtime), "fixture", "local", "default", ("x",), deadline,
            SourceIdentity("caller")))
        self.jobs.transition(row["job_id"], "queued")
        if run:
            self.jobs.transition(row["job_id"], "running")
        self.enterContext(patch.dict(os.environ, {"SANDBOX_DURABLE_JOB_ID": row["job_id"]}))
        return row["job_id"]

    def test_the_limit_is_what_is_left_of_the_job(self):
        self._job(1800)
        self.assertTrue(1790 <= current_job_remaining_seconds(self.path) <= 1800)
        self.assertTrue(1730 <= _remote.remote_push_timeout_for_current_job() <= 1740)

    def test_a_short_job_keeps_time_to_report_the_timeout(self):
        for deadline, expected in ((300, 240), (240, 180), (100, 75), (60, 45), (4, 3), (3, 2), (2, 1)):
            with self.subTest(deadline), patch(
                    "sandbox.jobs.owner_evidence.current_job_remaining_seconds", return_value=deadline), \
                    patch.dict(os.environ, {"SANDBOX_DURABLE_JOB_ID": "a" * 32}):
                self.assertEqual(_remote.remote_push_timeout_for_current_job(), expected)

    def test_time_the_caller_keeps_is_not_given_to_the_push(self):
        for left, expected in ((300, 240), (100, 40), (61, 1), (60, None), (30, None)):
            with self.subTest(left), patch(
                    "sandbox.jobs.owner_evidence.current_job_remaining_seconds", return_value=left), \
                    patch.dict(os.environ, {"SANDBOX_DURABLE_JOB_ID": "a" * 32}), \
                    patch.object(_remote, "push_commits") as push:
                if expected is None:
                    with self.assertRaises(_remote.RemotePushNoTime):
                        server_cli_target.push_host_commits({"ssh": "u@h"}, "/p", "/t", "main", keep_seconds=60)
                    push.assert_not_called()
                else:
                    server_cli_target.push_host_commits({"ssh": "u@h"}, "/p", "/t", "main", keep_seconds=60)
                    self.assertEqual(push.call_args.kwargs, {"push_timeout": expected})

    def test_short_job_without_reporting_budget_skips_push(self):
        for left in (1, 0):
            with self.subTest(left), patch(
                    "sandbox.jobs.owner_evidence.current_job_remaining_seconds", return_value=left), \
                    patch.dict(os.environ, {"SANDBOX_DURABLE_JOB_ID": "a" * 32}), \
                    patch.object(_remote, "push_commits") as push, \
                    self.assertRaises(_remote.RemotePushNoTime) as raised:
                server_cli_target.push_host_commits({"ssh": "u@h"}, "/p", "/t", "main")
            push.assert_not_called()
            self.assertIn(f"was not sent: this job ends in {left} seconds", str(raised.exception))
            self.assertEqual(deploy_cmd._deploy_error_code(raised.exception, "main"), "remote_push_no_time_left")

    def test_deploy_refuses_a_job_without_time_before_it_reads_the_remote(self):
        out = io.StringIO()
        args = types.SimpleNamespace(remote="box", json=True, project_dir=str(self.runtime))
        with patch.object(_remote, "remote_push_timeout_for_current_job",
                          side_effect=_remote.RemotePushNoTime(1)), \
                patch.object(_remote, "get_remote", side_effect=AssertionError("no remote")), \
                redirect_stdout(out), self.assertRaises(SystemExit):
            deploy_cmd.cmd_deploy({}, args)
        self.assertEqual(json.loads(out.getvalue())["error_code"], "remote_push_no_time_left")

    def test_ceiling(self):
        self._job(20000)
        self.assertEqual(_remote.remote_push_timeout_for_current_job(), 3600)

    def test_no_job_or_a_job_that_does_not_run_gives_no_limit(self):
        with patch.dict(os.environ):
            os.environ.pop("SANDBOX_DURABLE_JOB_ID", None)
            self.assertIsNone(_remote.remote_push_timeout_for_current_job())
        self._job(1800, run=False)
        self.assertIsNone(_remote.remote_push_timeout_for_current_job())

    def test_a_push_uses_it_unless_the_caller_gave_one(self):
        self._job(1800)
        with patch.object(_remote, "push_commits", return_value="a" * 40) as push:
            server_cli_target.push_host_commits({"ssh": "u@h"}, "/p", "/t", "main")
            self.assertTrue(1730 <= push.call_args.kwargs["push_timeout"] <= 1740)
            server_cli_target.push_host_commits({"ssh": "u@h"}, "/p", "/t", "main", push_timeout=300)
            self.assertEqual(push.call_args.kwargs["push_timeout"], 300)


class HostApplyPushTests(unittest.TestCase):
    def setUp(self):
        self.fixture = _HostingOwnerFixture(self, _public_acme_manifest())
        self.enterContext(patch.dict(
            os.environ, {"SANDBOX_DURABLE_JOB_ID": self.fixture.context["job_id"]}))

    def test_apply_pushes_within_its_job_deadline(self):
        # The fixture's job has a deadline of 300 s; 60 s stay for the report.
        self.fixture.apply(progress=lambda _message: None)
        options = self.fixture.push.call_args.kwargs
        self.assertTrue(120 < options["push_timeout"] <= 240, options)
        # So the push reports on stderr, with and without --json; stdout is the result.
        self.assertNotIn("progress", options)

    def test_apply_without_push_time_changes_nothing(self):
        for answers in ([_remote.RemotePushNoTime(1)], [240, _remote.RemotePushNoTime(1)]):
            with self.subTest(checks=len(answers)), \
                    patch.object(_remote, "remote_push_timeout_for_current_job", side_effect=answers), \
                    self.assertRaises(_remote.RemotePushNoTime):
                self.fixture.apply()
        for effect in (self.fixture.push, self.fixture.update, self.fixture.compose, self.fixture.configure_edge):
            effect.assert_not_called()

    def _failed_command(self, error, *, as_json=True):
        """The whole ``sb host apply`` with a push that fails; returns what it printed."""
        self.fixture.push.side_effect = error
        args = types.SimpleNamespace(
            action="apply", project_dir=str(self.fixture.root), environment=None,
            remote=self.fixture.remote_name, confirm=True, json=as_json, allow_zone_ssl_change=False)
        self.fixture.patch.object(hosting_cmd, "_cloudflare_drift", return_value={"configured": False})
        self.fixture.patch.object(hosting_cmd, "_declared_secret_sources", return_value=set())
        self.fixture.patch.object(hosting_cmd.hosting, "load_host_state", return_value=self.fixture.state)
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err), self.assertRaises(SystemExit) as stopped:
            hosting_cmd.cmd_host(None, args)
        self.assertEqual(stopped.exception.code, 1)
        return out.getvalue() if as_json else out.getvalue() + err.getvalue()

    def test_a_failed_push_says_that_a_new_apply_is_allowed(self):
        for error in (_remote.RemotePushTimeout(240), _remote.RemotePushFailed("git push to remote failed")):
            for as_json in (True, False):
                with self.subTest(error=type(error).__name__, json=as_json):
                    self.setUp()
                    printed = self._failed_command(error, as_json=as_json)
                    text = json.loads(printed)["message"] if as_json else printed
                    self.assertIn("nothing changed on the site; a new apply is allowed", text)
                    self.assertNotIn("inspect the", text)
                    if as_json:
                        self.assertEqual(json.loads(printed)["delivery"]["execution_state"], "failed")

    def test_a_failed_cleanup_is_named_and_a_new_apply_is_still_allowed(self):
        self.fixture.patch.object(hosting_cmd, "_release_host_apply_reservation",
                                  side_effect=RuntimeError("the server is gone"))
        payload = json.loads(self._failed_command(_remote.RemotePushTimeout(240)))
        self.assertEqual((payload["code"], payload["detail"]["timeout_seconds"]), ("remote_push_timeout", 240))
        self.assertIn("rollback-space cleanup: the server is gone", payload["message"])
        self.assertIn("nothing changed on the site; a new apply is allowed", payload["message"])
        self.assertNotIn("inspect the", payload["message"])

    def test_a_push_that_leaves_the_outcome_open_asks_for_an_inspection(self):
        claim = self.fixture.patch.object(hosting_cmd, "_refuse_proxied_records_for_private")
        claim.side_effect = lambda *_a: self.holder.update(unrecorded_effect=True)
        close = hosting_cmd._apply_host_unleased

        def apply(*args, **kwargs):
            self.holder = kwargs["delivery_holder"]
            return close(*args, **kwargs)
        self.fixture.patch.object(hosting_cmd, "_apply_host_unleased", side_effect=apply)
        payload = json.loads(self._failed_command(_remote.RemotePushTimeout(240)))
        self.assertEqual(payload["delivery"]["execution_state"], "unknown")
        self.assertIn("inspect the remote deployment state before retrying", payload["message"])
        self.assertNotIn("a new apply is allowed", payload["message"])

    def test_a_timeout_reaches_the_json_envelope_with_the_option_that_raises_it(self):
        payload = json.loads(self._failed_command(
            _remote.RemotePushTimeout(240, sent="45% of the objects, 3.21 MiB")))
        self.assertEqual(payload["code"], "remote_push_timeout")
        self.assertEqual(payload["detail"], {"timeout_seconds": 240, "sent": "45% of the objects, 3.21 MiB"})
        self.assertIn("raise the limit with `sb job-start --local --timeout SECONDS` (at most 3600)",
                      payload["message"])
        self.fixture.update.assert_not_called()


class PushTimeoutAdviceTests(unittest.TestCase):
    def test_at_the_maximum_it_does_not_offer_a_longer_limit(self):
        text = str(_remote.RemotePushTimeout(3600, raise_with="sb deploy --deploy-timeout SECONDS"))
        self.assertIn("longest push limit", text)
        self.assertNotIn("--deploy-timeout", text)

    def test_deploy_reports_a_stable_code(self):
        self.assertEqual(deploy_cmd._deploy_error_code(_remote.RemotePushTimeout(120), "main"),
                         "remote_push_timeout")

    def test_job_submission_names_the_option_and_the_run_without_history(self):
        def deploy(_remote_record, _root, *, push_timeout=None):
            raise _remote.RemotePushTimeout(push_timeout, sent="10% of the objects")
        transport = RemoteJobTransport(deploy=deploy, ssh_run=lambda *_a, **_k: None,
                                       remote_lookup=lambda _name: {})
        with self.assertRaises(RemoteJobSourcePushTimeout) as raised:
            transport._deploy({}, "/private/project", deployment_timeout=900)
        payload = raised.exception.to_payload(remote="box", operation="job-start")
        self.assertEqual(payload["code"], "remote_push_timeout")
        text = str(raised.exception)
        for part in ("after 900 seconds before job acceptance", "10% of the objects",
                     "`--timeout SECONDS`", "`sb run --remote NAME --project-dir DIR -- COMMAND`"):
            self.assertIn(part, text)
        self.assertNotIn("/private/project", text)


class DirtyCheckoutRefusalTests(unittest.TestCase):
    def setUp(self):
        self.work = _checkout(self)
        (self.work / "a.txt").write_text("changed\n")
        for index in range(6):
            (self.work / f"note-{index}.md").write_text("x\n")

    def test_source_commit_conflict_names_a_bounded_list_and_the_way_on(self):
        with self.assertRaises(RemoteJobSourceCommitConflict) as raised:
            require_source_commit_matches_tree(str(self.work), _git(self.work, "rev-parse", "HEAD"))
        text = str(raised.exception)
        self.assertIn("(changed: a.txt, note-0.md, note-1.md, note-2.md, note-3.md and 2 more)", text)
        self.assertIn("drop --source-commit to send the current files", text)
        self.assertIn("sb run --remote NAME", text)

    def test_source_ref_refusal_names_the_files(self):
        with self.assertRaises(ValueError) as raised:
            _remote.resolve_source_ref(self.work, "HEAD")
        self.assertIn("(changed: a.txt, note-0.md,", str(raised.exception))
        self.assertIn("leave out --source-ref", str(raised.exception))

    def test_a_file_name_cannot_add_lines_to_a_refusal(self):
        self.assertEqual(_remote.changed_files_text(untracked=["a\nb"]), " (changed: a?b)")
        self.assertEqual(_remote.changed_files_text(), "")

    def test_host_apply_refusal_names_the_files(self):
        validated = {"project_root": str(self.work), "environment": "temporary",
                     "deploy": {"allowed_branches": ["main"], "require_clean": True}}
        with self.assertRaises(hosting_cmd.hosting.HostingError) as raised:
            hosting_cmd._validate_apply_source(validated)
        self.assertIn("temporary requires a clean working tree (changed: a.txt, note-0.md,",
                      str(raised.exception))
        self.assertIn(".gitignore", str(raised.exception))


class JobStartWithoutGitTests(unittest.TestCase):
    def test_job_start_offers_the_run_that_needs_no_git(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        out = io.StringIO()
        with redirect_stdout(out), self.assertRaises(SystemExit):
            _refuse_non_git_source(types.SimpleNamespace(project_dir=root, remote="box", json=True))
        self.assertIn("`sb run --remote box --project-dir DIR -- COMMAND`",
                      json.loads(out.getvalue())["hint"])


class RemoteCiSourceTests(unittest.TestCase):
    def _preflight(self, root, flow, remote):
        args = types.SimpleNamespace(action="preflight", workflow=str(flow), project_dir=str(root),
                                     remote=remote, json=True, runtime="none", output_limit=None)
        out, code = io.StringIO(), 0
        with redirect_stdout(out):
            try:
                ci_cmd.cmd_ci(None, args)
            except SystemExit as stop:
                code = stop.code
        return code, json.loads(out.getvalue())

    def test_remote_preflight_refuses_a_folder_the_run_would_refuse(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        flow = root / "ci.yml"
        flow.write_text("name: t\non: push\njobs:\n  a:\n    runs-on: ubuntu-latest\n"
                        "    steps:\n      - run: echo ok\n")
        code, payload = self._preflight(root, flow, "box")
        self.assertEqual((code, payload["code"], payload["bytes_transferred"], payload["project_dir"]),
                         (1, "source_not_git_checkout", 0, str(root)))
        # A workflow cannot run through `sb run`, so it is not offered.
        self.assertNotIn("sb run", payload["hint"])
        self.assertTrue(self._preflight(root, flow, None)[1]["compatible"])
        _git(root, "init", "-q")
        _git(root, "add", ".")
        _git(root, "commit", "-qm", "one")
        self.assertTrue(self._preflight(root, flow, "box")[1]["compatible"])


if __name__ == "__main__":
    unittest.main()
