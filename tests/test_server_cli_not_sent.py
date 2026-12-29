"""A joined-remote host command that failed before its job was sent says so, with the cause.

Feedback f130ae25, be9972a7, 816ae0b9, ace34fae, d6330395: through the real
``dispatch_server_cli`` and ``RemoteJobTransport``, with only SSH, the source
upload and the identity read replaced.
"""

from __future__ import annotations

from argparse import Namespace
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import shlex
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from sandbox.application import server_cli as sdk
from sandbox.commands import preview_server
from sandbox.core import _remote
from sandbox.hosting import server_cli_dispatch as dispatch
from sandbox.secrets import remote_metadata
from tests.subprocess_support import run_test_process

RECORD = {"joined": True, "provisioned": True, "control_transport": "tailscale", "ssh": "u@box",
          "mcp_service": {"ownership_marker": "a" * 24, "runtime_revision": "b" * 24}}
OBSERVED = {"schema_version": 1, "ok": True, "target_identity": "c" * 24, "ownership_marker": "a" * 24,
            "runtime_revision": "b" * 24, "capabilities": [
                sdk.CONTRACT, "job.acceptance-receipt.v1", "job.source-content.v1", dispatch.STACK_REF_CONTRACT],
            "server_cli_apply_capabilities": [dispatch.SOURCE_BRANCH_CONTRACT, dispatch.NESTED_APPLY_CONTRACT]}
SECRET = "token=sk-live-SECRET123"


CONFLICT = "request id was already used for a different submission"
# How a server that holds the id for another submission answers `job-start --json`:
# a runtime without the error boundary (677e76a35 and older), then a current one.
CONFLICT_REPLIES = {
    "traceback": SimpleNamespace(returncode=1, stdout="", stderr=(
        "Traceback (most recent call last):\n  File \"registry.py\", line 836, in replay\n"
        "    raise RequestIdConflict(\n        \"" + CONFLICT + "\")\n"
        "sandbox.jobs.registry.RequestIdConflict: " + CONFLICT + "\n")),
    "typed": SimpleNamespace(returncode=1, stderr="", stdout=json.dumps(
        {"ok": False, "code": "internal_error", "error": {
            "code": "internal_error", "type": "RequestIdConflict", "message": CONFLICT}}))}


def _git(root: Path, *argv: str) -> str:
    return run_test_process(["git", "-c", "commit.gpgsign=false", "-c", "init.defaultBranch=main", *argv],
                            cwd=str(root), check=True, capture_output=True, text=True).stdout.strip()


class NotSentTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        _git(self.root, "init", "-q")
        _git(self.root, "config", "user.name", "Fixture Person")
        _git(self.root, "config", "user.email", "fixture@example.invalid")
        (self.root / "sandbox.hosting.yml").write_text("version: 1\n")
        _git(self.root, "add", ".")
        _git(self.root, "commit", "-q", "-m", "fixture")
        self.jobs = []  # job-start commands that reached the fake SSH
        self.reply = SimpleNamespace(returncode=255, stdout="", stderr="")
        self.capabilities = SimpleNamespace(returncode=0, stdout=json.dumps(OBSERVED), stderr="")
        self.deploy = Mock(side_effect=AssertionError("no upload expected"))
        self.identity = Mock(return_value={"target_identity": "c" * 24})
        for item in (patch.object(sdk, "server_cli_context_if_selected", return_value=None),
                     patch.object(_remote, "get_remote", return_value=RECORD),
                     patch.object(_remote, "ssh_run", self._ssh),
                     patch.object(_remote, "remote_sb_path", return_value="/srv/sandbox/sb-src/sb"),
                     patch.object(_remote, "deploy_exact_working_tree", self.deploy),
                     patch("sandbox.resources.context.authenticated_target_identity", self.identity)):
            self.enterContext(item)

    def _ssh(self, _remote_entry, command, *_args, **_kwargs):
        if "job-start" in command:
            self.jobs.append(command)
            return self.reply
        return self.capabilities

    def _args(self, action="plan", stack_action=None, extra=(), **values):
        words = ("host", action, *((stack_action,) if stack_action else ()))
        fields = {"action": action, "image_action": stack_action, "confirm": False, "plan": False,
                  "remote": "box", "project_dir": str(self.root), "template": None, "request_id": None,
                  "timeout": None, "json": True, **values}
        return Namespace(**fields, _server_cli_argv=(
            *words, "--remote", "box", "--project-dir", str(self.root), *extra))

    def _refuse(self, args, run=dispatch.dispatch_host_if_selected) -> dict:
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            run(args)
        self.assertNotIn(SECRET, output.getvalue())
        return json.loads(output.getvalue().strip().splitlines()[-1])

    def _up(self, *extra, **values):
        """The argv `host stack up` hands to the dispatcher."""
        template = str(self.root / "sandbox.hosting.yml")
        with patch.object(sdk, "dispatch_server_cli", return_value={"ok": True, "job_id": "d" * 32}) as submit, \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            dispatch.dispatch_host_if_selected(self._args(
                "stack", "up", extra=("--template", template, *extra), template=template, plan=True, **values))
        return submit.call_args

    def test_an_invalid_request_id_is_refused_before_any_remote_call(self):
        payload = self._refuse(self._args(request_id="r" * 70))
        self.assertEqual((payload["code"], payload["acceptance"], payload["submitted"]),
                         ("server_cli_request_id_invalid", "not_accepted", False))
        self.assertIn("1 to 64", payload["error"])
        self.assertIn("70", payload["error"])
        self.identity.assert_not_called()
        self.assertEqual(self.jobs, [])

    def test_an_invalid_command_is_refused_with_its_reason(self):
        payload = self._refuse(self._args(request_id="mine", timeout=-5))
        self.assertEqual((payload["code"], payload["acceptance"], payload["submitted"]),
                         ("server_cli_request_invalid", "unknown", False))
        self.assertIn("Not submitted: ", payload["error"])
        self.assertRegex(payload["error"], "(?i)timeout|deadline")
        self.identity.assert_not_called()

    def test_an_unreadable_server_names_the_cause_and_sends_nothing(self):
        from sandbox.resources.host_memory.remote import RemoteProtocolError
        self.identity.side_effect = RemoteProtocolError(
            "remote_budget_exhausted", "identity observation exhausted its budget " + SECRET)
        fresh = self._refuse(self._args())
        self.assertEqual((fresh["code"], fresh["acceptance"], fresh["submitted"]),
                         ("remote_budget_exhausted", "not_accepted", False))
        self.assertIn("exhausted its budget", fresh["error"])
        own = self._refuse(self._args(request_id="mine"))
        # An earlier attempt with the caller's id may be accepted; this one sent nothing.
        self.assertEqual((own["code"], own["acceptance"], own["submitted"]),
                         ("remote_budget_exhausted", "unknown", False))
        self.assertIn("This attempt sent nothing", own["error"])
        self.assertIn("same --request-id", own["error"])
        self.assertEqual(self.jobs, [])

    def test_a_failed_capability_read_relays_the_remote_error(self):
        self.capabilities = SimpleNamespace(returncode=1, stdout=json.dumps(
            {"ok": False, "code": "registry_locked", "error": "the job registry is locked"}), stderr="")
        payload = self._refuse(self._args(request_id="mine"))
        self.assertEqual((payload["code"], payload["acceptance"]),
                         ("server_cli_execution_unavailable", "not_accepted"))
        self.assertIn("the job registry is locked", payload["error"])

    def test_a_missing_contract_is_named(self):
        self.capabilities = SimpleNamespace(
            returncode=0, stdout=json.dumps({**OBSERVED, "capabilities": []}), stderr="")
        self.assertIn("contract is unavailable or changed", self._refuse(self._args())["error"])

    def test_a_project_name_the_deploy_refuses_is_shown(self):
        config_error = type("ConfigError", (Exception,), {})
        self.deploy.side_effect = config_error("invalid project slug 'a.b'; use a WordPress plugin slug")
        payload = self._refuse(self._args())
        self.assertEqual((payload["code"], payload["acceptance"]),
                         ("server_cli_source_unavailable", "not_accepted"))
        self.assertIn("invalid project slug 'a.b'", payload["error"])

    def test_a_lost_reply_after_the_send_stays_unknown(self):
        for request_id in (None, "mine"):
            with self.subTest(request_id=request_id):
                self.jobs.clear()
                with patch.object(dispatch, "_head_commit", return_value=None):
                    args = self._args("destroy", project_dir=None, request_id=request_id, name="demo")
                    args._server_cli_argv = ("host", "destroy", "--remote", "box", "--name", "demo")
                    payload = self._refuse(args)
                self.assertEqual(len(self.jobs), 1)
                self.assertEqual((payload["code"], payload["acceptance"]),
                                 ("server_cli_acceptance_unknown", "unknown"))
                self.assertNotIn("submitted", payload)

    def test_a_refusal_answered_by_the_server_is_relayed(self):
        self.reply = SimpleNamespace(returncode=1, stderr="", stdout=json.dumps(
            {"ok": False, "code": "workspace_owner_conflict", "error": "workspace belongs to another project"}))
        with patch.object(dispatch, "_head_commit", return_value=None):
            args = self._args("destroy", project_dir=None, name="demo")
            args._server_cli_argv = ("host", "destroy", "--remote", "box", "--name", "demo")
            payload = self._refuse(args)
        self.assertEqual(payload["acceptance"], "unknown")
        self.assertIn("workspace belongs to another project", payload["error"])

    def test_a_local_step_names_its_reason(self):
        args = self._args(project_dir=str(self.root / "missing"))
        payload = self._refuse(args)
        self.assertEqual((payload["acceptance"], payload["submitted"]), ("not_accepted", False))
        self.assertIn("No such file", payload["error"])

    def test_preview_and_secrets_report_the_same_way(self):
        from sandbox.resources.host_memory.remote import RemoteProtocolError
        self.identity.side_effect = RemoteProtocolError("remote_budget_exhausted", "no budget left")
        preview = Namespace(action="list", remote="box", project_dir=str(self.root), request_id=None,
                            confirm=False, name=None, json=True,
                            _server_cli_argv=("preview", "list", "--remote", "box"))
        payload = self._refuse(preview, preview_server.dispatch_preview_if_selected)
        self.assertEqual((payload["code"], payload["acceptance"]), ("remote_budget_exhausted", "not_accepted"))
        secret = Namespace(action="source-info", remote="box", project_dir=str(self.root), request_id="mine",
                           timeout=60, source="shared", json=True)
        payload = self._refuse(secret, remote_metadata.dispatch_remote_metadata)
        self.assertEqual((payload["code"], payload["submitted"]), ("remote_budget_exhausted", False))
        secret.request_id = "r" * 70
        with self.assertRaisesRegex(ValueError, "remote_metadata_request_invalid"):
            remote_metadata.dispatch_remote_metadata(secret)

    def test_timeout_is_the_job_deadline_and_not_a_server_argument(self):
        for extra in (("--timeout", "120"), ("--timeout=120",)):
            with self.subTest(extra=extra):
                call = self._up(*extra, timeout=120)
                self.assertEqual(call.kwargs["timeout_seconds"], 120)
                self.assertFalse([item for item in call.args[1] if item.startswith("--timeout") or item == "120"])

    def test_joined_timeout_zero_and_abbreviated_option(self):
        # argparse accepts any unique prefix, and the server would refuse it after acceptance.
        plain = self._up().args[1]
        for extra in (("--timeo", "120"), ("--ti=120",), ("--timeout", "60", "--timeou", "120")):
            with self.subTest(extra=extra):
                call = self._up(*extra, timeout=120)
                self.assertEqual(call.kwargs["timeout_seconds"], 120)
                self.assertEqual(call.args[1], plain)
        for value in (0, -5):
            with self.subTest(timeout=value), patch.object(sdk, "dispatch_server_cli") as submit:
                payload = self._refuse(self._args(extra=("--timeout", str(value)), timeout=value))
                self.assertEqual((payload["code"], payload["acceptance"], payload["submitted"]),
                                 ("server_cli_request_invalid", "not_accepted", False))
                self.assertIn("--timeout", payload["error"])
                submit.assert_not_called()

    def test_stack_up_replays_preupgrade_request(self):
        """The argv is part of the request digest, so it stays what older controllers sent."""
        commit = _git(self.root, "rev-parse", "HEAD")
        reference = "--server-cli-stack-ref=" + json.dumps(
            {"commit": commit, "ref": "HEAD", "ref_branch": "main"}, sort_keys=True, separators=(",", ":"))
        sent = ["host", "stack", "up", "--remote", "box", "--project-dir", ".",
                "--template", "sandbox.hosting.yml"]
        self.assertEqual(self._up(request_id="mine").args[1], [*sent, reference])
        self.assertEqual(self._up("--owner", "Someone", owner="Someone").args[1],
                         [*sent, "--owner", "Someone", reference])

    def test_stack_up_replays_preupgrade_request_with_timeout(self):
        """An older controller left --timeout in the retained argv: the same id returns that job."""
        from sandbox.transports.remote_jobs import RemoteJobTransportError
        template = str(self.root / "sandbox.hosting.yml")
        reference = self._up().args[1][-1]
        for option in (("--timeout", "120"), ("--timeout=120",), ("--timeo", "120")):
            retained = ["host", "stack", "up", "--remote", "box", "--project-dir", ".",
                        "--template", "sandbox.hosting.yml", *option, reference]
            receipt = {"ok": True, "job_id": "d" * 32, "request_id": "mine", "idempotent_replay": True}

            def server(_remote_name, argv, **kwargs):
                self.assertEqual((kwargs["request_id"], kwargs["timeout_seconds"]), ("mine", 120))
                if list(argv) == retained:
                    return receipt
                error = RemoteJobTransportError("remote job acceptance failed: " + CONFLICT, retryable=False)
                error.request_id_conflict = True
                raise error

            output = io.StringIO()
            with self.subTest(option=option), redirect_stderr(io.StringIO()), redirect_stdout(output), \
                    patch.object(sdk, "dispatch_server_cli", side_effect=server) as submit:
                dispatch.dispatch_host_if_selected(self._args(
                    "stack", "up", extra=("--template", template, *option), template=template, plan=True,
                    timeout=120, request_id="mine"))
                self.assertEqual(submit.call_count, 2)
                self.assertEqual(json.loads(output.getvalue().splitlines()[0])["job_id"], "d" * 32)

    def _destroy(self, *option, **values):
        args = self._args("destroy", project_dir=None, name="demo", request_id="mine", **values)
        args._server_cli_argv = ("host", "destroy", "--remote", "box", "--name", "demo", *option)
        with patch.object(dispatch, "_head_commit", return_value=None):
            payload = self._refuse(args)
        return payload, [shlex.split(job)[shlex.split(job).index("--") + 1:] for job in self.jobs]

    def test_a_second_conflict_is_reported_as_a_conflict(self):
        for name, self.reply in CONFLICT_REPLIES.items():
            for option, values, sends in ((("--timeout", "60"), {"timeout": 60}, 2), ((), {}, 1)):
                with self.subTest(name, option=option):
                    self.jobs.clear()
                    payload, commands = self._destroy(*option, **values)
                    self.assertEqual(["--timeout" in command for command in commands], [False, True][:sends])
                    self.assertEqual((payload["code"], payload["acceptance"], payload["request_id"]),
                                     ("server_cli_request_id_conflict", "unknown", "mine"))
                    self.assertIn("different submission", payload["error"])
                    self.assertNotIn("Traceback", payload["error"])

    def test_an_unknown_id_never_gets_the_base_form_argv(self):
        """Only the server's proof that it holds the id allows a second submission."""
        def refused(message, **fields):
            return SimpleNamespace(returncode=1, stderr="", stdout=json.dumps(
                {"ok": False, "code": "refused", "error": message, **fields}))
        replies = {"lost": SimpleNamespace(returncode=255, stdout="", stderr=""),
                   "lost with text": SimpleNamespace(returncode=255, stdout="", stderr=CONFLICT),
                   "quoted": SimpleNamespace(returncode=1, stdout="", stderr="hint: " + CONFLICT + "?"),
                   "other refusal": refused("workspace belongs to another project"),
                   "no receipt": SimpleNamespace(returncode=0, stdout="{}", stderr="")}
        for name, self.reply in replies.items():
            with self.subTest(name):
                self.jobs.clear()
                payload, commands = self._destroy("--timeout", "60", timeout=60)
                self.assertEqual(len(commands), 1)
                self.assertNotIn("--timeout", commands[0])
                self.assertEqual(payload["code"], "server_cli_acceptance_unknown")

    def test_the_registry_conflict_is_the_one_the_transport_knows(self):
        from sandbox.jobs.models import JobSubmission, SourceIdentity
        from sandbox.jobs.registry import JobRepository, RequestIdConflict
        from sandbox.transports.remote_jobs import _request_id_conflict
        repository = JobRepository(self.root / "jobs.sqlite3")
        self.addCleanup(repository.close)

        def submission(word):
            return JobSubmission(
                kind="exec", project_root=str(self.root), project_identity="fixture", target_kind="local",
                remote_name=None, workspace_label="default", argv=("echo", word), deadline_seconds=60,
                source=SourceIdentity("fixture"), request_id="mine")
        repository.accept(submission("a"))
        for attempt in (repository.accept, repository.replay):
            with self.assertRaises(RequestIdConflict) as caught:
                attempt(submission("b"))
            kind = type(caught.exception)
            line = f"{kind.__module__}.{kind.__qualname__}: {caught.exception}"
            self.assertTrue(_request_id_conflict("Traceback:\n" + line, 1))
            self.assertTrue(_request_id_conflict(str(caught.exception), 1))
            self.assertFalse(_request_id_conflict(line, 255))

    def test_stack_ref_timeout_withholds_child_argv(self):
        canary = "customer-canary-branch"
        command = ["git", "-C", "/private/canary-folder", "rev-parse", canary]
        wrapped = RuntimeError(f"cannot run {command}")
        wrapped.__cause__ = subprocess.CalledProcessError(128, command)
        failures = {"timeout": (subprocess.TimeoutExpired(command, 60), "timed out after 60 seconds"),
                    "exit": (subprocess.CalledProcessError(128, command), "exit status 128"),
                    "wrapped": (wrapped, "cannot run"),
                    "missing": (FileNotFoundError(2, "No such file or directory", "/private/canary-folder"),
                                "No such file or directory")}
        template = str(self.root / "sandbox.hosting.yml")
        for name, (failure, shown) in failures.items():
            for as_json in (True, False):
                stdout, stderr = io.StringIO(), io.StringIO()
                with self.subTest(name, json=as_json), redirect_stdout(stdout), redirect_stderr(stderr), \
                        patch("sandbox.commands.host_stack.subprocess.run", side_effect=failure), \
                        self.assertRaises(SystemExit):
                    dispatch.dispatch_host_if_selected(self._args(
                        "stack", "up", extra=("--template", template, "--ref", canary), template=template,
                        ref=canary, plan=True, json=as_json))
                text = stdout.getvalue() + stderr.getvalue()
                self.assertNotIn("canary", text)
                self.assertIn(shown, text)
                self.assertIn("server_cli_execution_unavailable", text)
                if name != "wrapped":
                    self.assertIn("resolving the stack ref", text)

    def test_unsent_retry_preserves_prior_acceptance_uncertainty(self):
        """A local refusal cannot say what an earlier attempt with the same id did."""
        retries = {"zero": {"timeout": 0}, "negative": {"timeout": -5}, "too long": {"timeout": 10 ** 9},
                   "no folder": {"project_dir": str(self.root / "missing")}}
        for name, change in retries.items():
            for request_id, acceptance in (("mine", "unknown"), (None, "not_accepted")):
                with self.subTest(name, request_id=request_id):
                    payload = self._refuse(self._args(request_id=request_id, **change))
                    self.assertEqual((payload["acceptance"], payload["submitted"]), (acceptance, False))
                    self.assertEqual("an earlier attempt may already" in payload["error"], request_id == "mine")
        self.identity.assert_not_called()
        self.assertEqual(self.jobs, [])

    def test_invalid_request_id_is_never_echoed(self):
        """Someone may paste a secret into the option."""
        for request_id in ("r" * 65, "A1" * 64, "x" * 129, "no spaces here"):
            for as_json in (True, False):
                with self.subTest(length=len(request_id), json=as_json):
                    stdout, stderr = io.StringIO(), io.StringIO()
                    with redirect_stdout(stdout), redirect_stderr(stderr), self.assertRaises(SystemExit):
                        dispatch.dispatch_host_if_selected(self._args(request_id=request_id, json=as_json))
                    shown = stdout.getvalue() + stderr.getvalue()
                    self.assertNotIn(request_id, shown)
                    self.assertIn("1 to 64", shown)
                    self.assertIn(f"has {len(request_id)} characters", shown)


if __name__ == "__main__":
    unittest.main()
