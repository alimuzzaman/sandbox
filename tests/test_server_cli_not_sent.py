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

RECORD = {"joined": True, "provisioned": True, "control_transport": "tailscale", "ssh": "u@box",
          "mcp_service": {"ownership_marker": "a" * 24, "runtime_revision": "b" * 24}}
OBSERVED = {"schema_version": 1, "ok": True, "target_identity": "c" * 24, "ownership_marker": "a" * 24,
            "runtime_revision": "b" * 24, "capabilities": [
                sdk.CONTRACT, "job.acceptance-receipt.v1", "job.source-content.v1", dispatch.STACK_REF_CONTRACT],
            "server_cli_apply_capabilities": [dispatch.SOURCE_BRANCH_CONTRACT, dispatch.NESTED_APPLY_CONTRACT]}
SECRET = "token=sk-live-SECRET123"


def _git(root: Path, *argv: str) -> None:
    subprocess.run(["git", "-c", "commit.gpgsign=false", "-c", "init.defaultBranch=main", *argv],
                   cwd=str(root), check=True, capture_output=True, text=True)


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
        commit = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(self.root), check=True,
                                capture_output=True, text=True).stdout.strip()
        reference = "--server-cli-stack-ref=" + json.dumps(
            {"commit": commit, "ref": "HEAD", "ref_branch": "main"}, sort_keys=True, separators=(",", ":"))
        sent = ["host", "stack", "up", "--remote", "box", "--project-dir", ".",
                "--template", "sandbox.hosting.yml"]
        self.assertEqual(self._up(request_id="mine").args[1], [*sent, reference])
        self.assertEqual(self._up("--owner", "Someone", owner="Someone").args[1],
                         [*sent, "--owner", "Someone", reference])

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
