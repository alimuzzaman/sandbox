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
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from sandbox import cli
from sandbox.application import server_cli as sdk
from sandbox.commands import preview_server
from sandbox.config.facade import project_identity
from sandbox.core import _remote
from sandbox.hosting import server_cli_dispatch as dispatch
from sandbox.secrets import remote_metadata
from sandbox.transports.remote_jobs import RemoteJobTransport
from tests.subprocess_support import run_test_process

RECORD = {"joined": True, "provisioned": True, "control_transport": "tailscale", "ssh": "u@box",
          "mcp_service": {"ownership_marker": "a" * 24, "runtime_revision": "b" * 24}}
OBSERVED = {"schema_version": 1, "ok": True, "target_identity": "c" * 24, "ownership_marker": "a" * 24,
            "runtime_revision": "b" * 24, "capabilities": [
                sdk.CONTRACT, "job.acceptance-receipt.v1", "job.source-content.v1", dispatch.STACK_REF_CONTRACT],
            "server_cli_apply_capabilities": [dispatch.SOURCE_BRANCH_CONTRACT, dispatch.NESTED_APPLY_CONTRACT]}
SECRET = "token=sk-live-SECRET123"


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
        for timeout in (-5, 0):
            with self.subTest(timeout=timeout):
                payload = self._refuse(self._args(request_id="mine", timeout=timeout))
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
                    args = self._args("destroy", project_dir=None, request_id=request_id, target="demo/dev")
                    args._server_cli_argv = ("host", "destroy", "--remote", "box", "--target", "demo/dev")
                    payload = self._refuse(args)
                self.assertEqual(len(self.jobs), 1)
                self.assertEqual((payload["code"], payload["acceptance"]),
                                 ("server_cli_acceptance_unknown", "unknown"))
                self.assertNotIn("submitted", payload)

    def test_a_refusal_answered_by_the_server_is_relayed(self):
        self.reply = SimpleNamespace(returncode=1, stderr="", stdout=json.dumps(
            {"ok": False, "code": "workspace_owner_conflict", "error": "workspace belongs to another project"}))
        with patch.object(dispatch, "_head_commit", return_value=None):
            args = self._args("destroy", project_dir=None, target="demo/dev")
            args._server_cli_argv = ("host", "destroy", "--remote", "box", "--target", "demo/dev")
            payload = self._refuse(args)
        self.assertEqual(payload["acceptance"], "unknown")
        self.assertIn("workspace belongs to another project", payload["error"])

    def test_a_traceback_from_an_older_server_is_not_shown(self):
        self.reply = SimpleNamespace(returncode=1, stdout="", stderr=(
            'Traceback (most recent call last):\n  File "/srv/private/sandbox/jobs/registry.py", line 893, in submit\n'
            "    raise RequestIdConflict()\n"
            "sandbox.jobs.registry.RequestIdConflict: request id was already used for a different submission\n"))
        with patch.object(dispatch, "_head_commit", return_value=None):
            args = self._args("destroy", project_dir=None, request_id="mine", target="demo/dev")
            args._server_cli_argv = ("host", "destroy", "--remote", "box", "--target", "demo/dev")
            payload = self._refuse(args)
        self.assertEqual((payload["code"], payload["acceptance"]), ("server_cli_acceptance_unknown", "unknown"))
        self.assertNotIn("/srv/private", json.dumps(payload))
        self.assertNotIn("Traceback", json.dumps(payload))

    def test_a_traceback_cut_inside_a_long_server_path_is_not_shown(self):
        self.reply = SimpleNamespace(returncode=1, stdout="", stderr=(
            'Traceback (most recent call last):\n  File "/srv/private/' + "deep/" * 95 + 'registry.py", line 893, in submit\n'
            "    raise RequestIdConflict()\n"
            "sandbox.jobs.registry.RequestIdConflict: request id was already used for a different submission\n"))
        with patch.object(dispatch, "_head_commit", return_value=None):
            args = self._args("destroy", project_dir=None, request_id="mine", target="demo/dev")
            args._server_cli_argv = ("host", "destroy", "--remote", "box", "--target", "demo/dev")
            payload = self._refuse(args)
        self.assertEqual((payload["code"], payload["acceptance"]), ("server_cli_acceptance_unknown", "unknown"))
        self.assertNotIn("deep/", json.dumps(payload))
        self.assertIn("request id was already used", payload["error"])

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

    def _submission(self, *extra):
        """What ``sb host stack up`` submits, from its command line to the request digest."""
        spec = cli.COMMAND_SPECS.get("host")
        template = str(self.root / "sandbox.hosting.yml")
        argv = ["sb", "host", "stack", "up", "--remote", "box", "--project-dir", str(self.root),
                "--template", template, "--plan", "--json", "--request-id", "mine", *extra]
        reached = RuntimeError("captured")
        with patch.object(sys, "argv", argv), \
                patch.object(cli, "load_config", side_effect=AssertionError("laptop config lookup")), \
                patch.object(RemoteJobTransport, "_deploy", return_value={}), \
                patch.object(RemoteJobTransport, "_validate_deployment"), \
                patch.object(RemoteJobTransport, "_submit_deployed", side_effect=reached) as submit, \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.assertIsNotNone(spec.preconfiguration_dispatch)
            cli.main()
        return submit.call_args.args[2].as_dict()

    def test_joined_stack_up_submission_matches_base_with_and_without_timeout(self):
        """Pinned from 677e76a35: any change makes an older request id a different submission.

        The limit is only in the deadline. The server refuses ``--timeout`` in the
        command, so no older request that carried it can have run.
        """
        self.maxDiff = None
        reference = "--server-cli-stack-ref=" + json.dumps(
            {"commit": _git(self.root, "rev-parse", "HEAD"), "ref": "HEAD", "ref_branch": "main"},
            sort_keys=True, separators=(",", ":"))
        pinned = {
            "kind": "server-cli", "project_root": str(self.root),
            "project_identity": project_identity({"root": str(self.root)})["identity"],
            "target_kind": "remote", "remote_name": "box", "workspace_label": "server-cli",
            "workspace_mode": "persistent", "cwd_relative": ".", "execution_profile": "exec",
            "output_profile": "smart", "output_profile_definition": {}, "deadline_source": "explicit",
            "deadline_reminder": None, "stall_seconds": 300, "cancel_grace_seconds": 20,
            "cancel_on_stall": False, "cleanup_policy": "retain", "execution_policy_provenance": {
                "execution_profile": "explicit", "deadline": "explicit", "stall": "profile:explicit",
                "cancel_grace": "profile:explicit", "cancel_on_stall": "profile:explicit",
                "cleanup": "profile:explicit", "server_cli.target_identity": "c" * 24,
                "server_cli.runtime_revision": "b" * 24, "server_cli.ownership_marker": "a" * 24,
                "server_cli.remote_name": "box", "server_cli.target_metadata": "{}"},
            "request_id": "mine", "parent_job_id": None, "retry_of_job_id": None, "attempt": 1,
            "environment_keys": [], "artifact_paths": [], "depends_on": [], "failure_policy": "fail-fast",
            "compatibility_differences": [], "sync_relationship_id": None, "sync_generation_id": None,
            "source_access": None, "parallel_safe": False, "materialization_source_root": None,
            "source": {"identity": "server-cli-request", "commit": None, "dirty_digest": None}}
        for extra, seconds in (
                ((), 900), (("--timeout", "120"), 120), (("--timeout=120",), 120), (("--timeo", "120"), 120)):
            with self.subTest(extra=extra):
                self.assertEqual(self._submission(*extra), {
                    **pinned, "deadline_seconds": seconds, "argv": [
                        "host", "stack", "up", "--remote", "box", "--project-dir", ".",
                        "--template", "sandbox.hosting.yml", "--plan", "--json", "--request-id", "mine",
                        reference]})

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
        retries = {"negative": {"timeout": -5}, "too long": {"timeout": 10 ** 9},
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
