"""Access-only caller contracts; all authority/process ports are synthetic.

The actual selector, CLI handoff, alias selection and physical scope code run.
No provider, Docker, credential store, SSH or live durable job is invoked.
"""
from argparse import Namespace
from contextlib import redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import io
import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess
import tempfile
from types import MappingProxyType
import unittest
from unittest.mock import Mock, patch

from sandbox.application import server_cli as sdk
from sandbox.commands import host_stack
from sandbox.hosting import server_cli_dispatch as dispatch
from sandbox.hosting import server_cli_target as targets
from sandbox.hosting import server_target_selection as selection
from sandbox.hosting.target_resolution import TargetRefusal


class DispatchTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.template = self.root / "sandbox.hosting.yml"
        self.template.write_text("version: 1\n")
        self.args = Namespace(action="stack", image_action="up", confirm=True, plan=False,
            remote="box", project_dir=str(self.root), template=str(self.template), request_id="original",
            timeout=None, json=True, _server_cli_argv=("host", "stack", "up", "--remote", "box",
                "--project-dir", str(self.root), "--template", str(self.template), "--confirm"))
        self.enterContext(patch.object(sdk, "server_cli_context_if_selected", return_value=None))
        self.enterContext(patch.object(host_stack, "resolve_ref",
            return_value=host_stack.StackRef("HEAD", "e" * 40, "")))
        self.lookup = self.enterContext(patch("sandbox.core._remote.get_remote",
            return_value={"joined": True, "control_transport": "tailscale"}))
        self.submit = self.enterContext(patch.object(sdk, "dispatch_server_cli",
            return_value={"ok": True, "status": "accepted", "job_id": "d" * 32, "request_id": "original"}))

    def test_confirmed_stack_uses_original_receipt_and_relocates_only_source_paths(self):
        output = io.StringIO()
        with redirect_stdout(output), patch("sandbox.commands.hosting._secret_status",
                side_effect=AssertionError("controller secret access")):
            self.assertTrue(dispatch.dispatch_host_if_selected(self.args))
        args, kwargs = self.submit.call_args
        self.assertEqual(args[0], "box")
        self.assertEqual(args[1][args[1].index("--template") + 1], "sandbox.hosting.yml")
        self.assertEqual(args[1][args[1].index("--project-dir") + 1], ".")
        self.assertEqual(kwargs["request_id"], "original")
        printed = json.loads(output.getvalue())
        self.assertEqual(printed.pop("resume_cmd"), "sb job-status "
                         + self.submit.return_value["job_id"] + " --remote box --wait --follow-children")
        self.assertEqual(printed, self.submit.return_value)

    def _stack_down(self, *, caller, owner=None, force=False, record=True):
        """Dispatch ``stack down`` on a stack that alice owns; return (argv or None, refusal or None)."""
        self.submit.reset_mock()
        rows = [{"kind": "stack", "slug": "demo", "copy_id": "0000000a", "owner": {"label": "alice"}}]
        values = {"action": "stack", "image_action": "down", "name": "demo", "template": None,
                  "owner": owner, "force_owner": force, "_server_cli_argv": (
                      "host", "stack", "down", "--remote", "box", "--name", "demo", "--confirm",
                      *(("--owner", owner) if owner else ()), *(("--force-owner",) if force else ()))}
        output = io.StringIO()
        with patch.dict(self.args.__dict__, values), redirect_stdout(output), \
                patch.object(host_stack.naming, "_git", return_value=caller), \
                patch.object(host_stack, "_store", return_value=Mock(
                    list=lambda: {"records": rows if record else []})):
            try:
                dispatch.dispatch_host_if_selected(self.args)
            except SystemExit:
                self.submit.assert_not_called()
                return None, json.loads(output.getvalue())
        return self.submit.call_args.args[1], None

    def test_stack_down_carries_the_owners_git_name_to_the_server(self):
        argv, _ = self._stack_down(caller="Alice")
        self.assertIn("--owner=Alice", argv)
        argv, _ = self._stack_down(caller="bob", force=True)
        self.assertIn("--owner=bob", argv)
        # The caller's own flag is sent as given, once.
        argv, _ = self._stack_down(caller="bob", owner="alice")
        self.assertEqual([item for item in argv if item.startswith("--owner")], ["--owner"])

    def test_a_repeated_stack_down_returns_the_original_receipt(self):
        """The first ``down`` removed the stack and its record; the repeat must be the same request."""
        from sandbox.jobs.models import JobSubmission, SourceIdentity
        from sandbox.jobs.registry import JobRepository, RequestIdConflict
        jobs = JobRepository(self.root / "jobs")

        def accept(argv):
            return jobs.accept(JobSubmission(
                "server_cli", str(self.root), "project", "local", "original", tuple(argv), 60,
                SourceIdentity("sha256:" + "e" * 64, "f" * 40),
                request_id=self.submit.call_args.kwargs["request_id"]))
        for values in ({"caller": "Alice"}, {"caller": "alice", "owner": "alice"}, {"caller": ""},
                       {"caller": "bob", "force": True}):
            with self.subTest(values=values):
                self.args.request_id = "down-" + "-".join(map(str, values.values()))
                first, _ = self._stack_down(**values)
                receipt, replayed = accept(first)
                self.assertFalse(replayed)
                again, refusal = self._stack_down(**values, record=False)
                self.assertIsNone(refusal)
                repeated, replayed = accept(again)
                self.assertTrue(replayed)
                self.assertEqual(repeated["job_id"], receipt["job_id"])
                with self.assertRaises(RequestIdConflict):
                    accept([*again, "--force-owner"])

    def test_stack_down_of_another_persons_stack_is_refused_before_submission(self):
        for values in ({"caller": "bob"}, {"caller": "alice", "owner": "bob"}):
            with self.subTest(values=values):
                argv, refusal = self._stack_down(**values)
                self.assertIsNone(argv)
                self.assertEqual((refusal["code"], refusal["acceptance"]), ("stack_not_owner", "not_accepted"))
                self.assertIn("belongs to alice", refusal["error"])

    def test_stack_down_never_guesses_an_owner(self):
        # No git name: the server decides, and it refuses.
        argv, refusal = self._stack_down(caller="")
        self.assertIsNone(refusal)
        self.assertFalse([item for item in argv if item.startswith("--owner")])

    def test_unselected_commands_do_not_stage_cwd_or_consume_stdin(self):
        for action, subaction in (("logs", None), ("diagnose", None), ("validate", None)):
            with self.subTest(action=action):
                self.args.action, self.args.image_action = action, subaction
                self.args.project_dir = "/nonexistent/not-a-checkout"
                self.args._server_cli_argv = ("host", action, "--remote", "box", "--", "cat")
                self.assertFalse(dispatch.dispatch_host_if_selected(self.args))
        self.submit.assert_not_called()
        self.lookup.assert_not_called()

    def test_joined_observations_use_owner_dispatch_without_confirmation(self):
        for action, subaction in (("status", None), ("plan", None)):
            with self.subTest(action=action):
                self.submit.reset_mock()
                self.args.action, self.args.image_action = action, subaction
                self.args.confirm = False
                self.args._server_cli_argv = tuple(["host", action] +
                    ([subaction] if subaction else []) + ["--remote", "box",
                    "--project-dir", str(self.root), "--json"])
                with redirect_stdout(io.StringIO()), patch("sandbox.commands.hosting._secret_status",
                        side_effect=AssertionError("controller secret access")):
                    self.assertTrue(dispatch.dispatch_host_if_selected(self.args))
                self.submit.assert_called_once()
                argv = self.submit.call_args.args[1]
                self.assertNotIn("--confirm", argv)
                self.assertEqual(argv[argv.index("--project-dir") + 1], ".")
                self.assertNotIn("source_ref", self.submit.call_args.kwargs)

    def test_joined_credential_overrides_refuse_without_controller_fallback(self):
        for fields in ({"credential_scope": "personal-local"},
                       {"credential_source": "registered-source"}):
            with self.subTest(fields=fields), patch.dict(self.args.__dict__, fields):
                output = io.StringIO()
                with redirect_stdout(output), self.assertRaises(SystemExit) as caught:
                    dispatch.dispatch_host_if_selected(self.args)
                self.assertEqual(caught.exception.code, 1)
                self.assertEqual(json.loads(output.getvalue())["acceptance"], "not_accepted")
        self.submit.assert_not_called()

    def test_stack_plan_uses_owner_dispatch_and_preserves_plan_argv(self):
        self.args.plan, self.args.confirm = True, False
        self.args._server_cli_argv = tuple("--plan" if token == "--confirm" else token
                                           for token in self.args._server_cli_argv)
        with redirect_stdout(io.StringIO()):
            self.assertTrue(dispatch.dispatch_host_if_selected(self.args))
        self.submit.assert_called_once()
        self.assertIn("--plan", self.submit.call_args.args[1])
        self.assertNotIn("--confirm", self.submit.call_args.args[1])

    def test_nonjoined_credential_selection_keeps_controller_contract(self):
        self.lookup.return_value = {"joined": False}
        self.args.credential_scope = "personal-local"
        self.assertFalse(dispatch.dispatch_host_if_selected(self.args))
        self.submit.assert_not_called()

    def test_delimiter_is_refused_before_acceptance_for_automatic_apply(self):
        self.args._server_cli_argv += ("--", "cat")
        with redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as caught:
            dispatch.dispatch_host_if_selected(self.args)
        self.assertEqual(caught.exception.code, 1)
        self.submit.assert_not_called()

    def test_invalid_selected_job_never_falls_back_or_replays(self):
        with patch.object(sdk, "server_cli_context_if_selected", side_effect=sdk.ServerCLIUnavailable("revoked")):
            with redirect_stdout(io.StringIO()), self.assertRaises(SystemExit):
                dispatch.dispatch_host_if_selected(self.args)
        self.lookup.assert_not_called()
        self.submit.assert_not_called()

    def test_old_capability_and_unknown_effect_have_bounded_json_without_a_secret(self):
        marker = "token=sk-live-SECRET123"
        for error, acceptance in ((sdk.ServerCLIUnavailable(marker), "not_accepted"),
                                  (sdk.ServerCLIEffectUnknown(marker), "unknown")):
            with self.subTest(acceptance=acceptance), patch.object(sdk, "dispatch_server_cli", side_effect=error) as submit:
                output = io.StringIO()
                with redirect_stdout(output), self.assertRaises(SystemExit) as caught:
                    dispatch.dispatch_host_if_selected(self.args)
                self.assertEqual(caught.exception.code, 1)
                self.assertEqual(len(output.getvalue().splitlines()), 1)
                payload = json.loads(output.getvalue())
                self.assertEqual(payload["acceptance"], acceptance)
                self.assertEqual(payload["request_id"], "original")
                self.assertNotIn(marker, output.getvalue())
                submit.assert_called_once()

    def test_a_busy_source_lock_is_reported_as_busy_not_as_unknown_acceptance(self):
        from sandbox.core.remote_materialization import RemoteMaterializationBusy
        busy = RemoteMaterializationBusy("remote source materialization lock is busy; inspect with "
                                         "`sb remote materialization inspect box --operation-id "
                                         "OPERATION_ID --project-dir DIR`")
        try:
            raise RuntimeError("wrapped") from busy
        except RuntimeError as wrapped:
            error = wrapped
        for request_id, code, acceptance in ((None, "server_cli_source_busy", "not_accepted"),
                                             ("original", "server_cli_source_busy", "unknown")):
            with self.subTest(request_id=request_id):
                args = Namespace(**{**vars(self.args), "request_id": request_id})
                def started(*_args, **_kwargs):
                    self.assertTrue(args._server_cli_submission_started)
                    raise error
                with patch.object(sdk, "dispatch_server_cli", side_effect=started):
                    output = io.StringIO()
                    with redirect_stdout(output), self.assertRaises(SystemExit):
                        dispatch.dispatch_host_if_selected(args)
                payload = json.loads(output.getvalue())
                self.assertEqual((payload["code"], payload["acceptance"]), (code, acceptance))
                self.assertTrue(payload["source_busy"])
                self.assertIn("sb remote materialization inspect box", payload["error"])
                self.assertIs(payload["submitted"], False)

    def test_a_failed_source_deployment_is_not_accepted_for_a_fresh_request(self):
        from sandbox.transports.remote_jobs import RemoteJobAdmissionError
        marker = "untrusted-deploy-detail"
        capacity = RemoteJobAdmissionError({"code": "docker_network_capacity_exhausted"})
        for error, code in ((RuntimeError(marker), "server_cli_source_unavailable"),
                            (capacity, capacity.to_payload()["code"])):
            error.server_cli_not_submitted = True
            for request_id, expected in ((None, (code, "not_accepted")),
                                         ("original", (code, "unknown"))):
                with self.subTest(error=type(error).__name__, request_id=request_id):
                    args = Namespace(**{**vars(self.args), "request_id": request_id})
                    with patch.object(sdk, "dispatch_server_cli", side_effect=error):
                        output = io.StringIO()
                        with redirect_stdout(output), self.assertRaises(SystemExit):
                            dispatch.dispatch_host_if_selected(args)
                    payload = json.loads(output.getvalue())
                    self.assertEqual((payload["code"], payload["acceptance"]), expected)
                    self.assertNotIn(marker, output.getvalue())
                    if request_id is None:
                        self.assertIn(type(error).__name__, payload["error"])
                        if error is capacity:
                            self.assertEqual(payload["detail"]["side_effects"]["staging_started"], False)

    def test_unknown_receipt_retains_only_original_handle_and_refuses_replay(self):
        self.submit.return_value = {"status": "acceptance_unknown", "job_id": "d" * 32,
            "request_id": "original", "error": "untrusted raw response"}
        output = io.StringIO()
        with redirect_stdout(output), self.assertRaises(SystemExit):
            dispatch.dispatch_host_if_selected(self.args)
        payload = json.loads(output.getvalue())
        self.assertEqual(payload["job_id"], "d" * 32)
        self.assertEqual(payload["request_id"], "original")
        self.assertEqual(payload["acceptance"], "unknown")
        self.assertNotIn("untrusted raw response", output.getvalue())
        self.submit.assert_called_once()


class _OwnerTargetFixture(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.owner = sdk.ServerCliOwner(os.geteuid(), str(self.home), str(self.home),
            str(self.home / "sb"), "a" * 24, "b" * 24, "c" * 24)
        job_id = hashlib.sha256(self.id().encode()).hexdigest()[:32]
        self.context = sdk.ServerCLIContext(1, job_id, "original", str(self.home), "project",
            "source", "e" * 40, None, "a" * 24, "c" * 24,
            (datetime.now(timezone.utc) + timedelta(seconds=300)).isoformat(),
            ("host", "exec"), "box", MappingProxyType({"front_door": "nginx"}), self.owner)
        self.current = self.enterContext(patch.object(sdk, "validate_owner_current", return_value=self.context))
        self.selected_context = self.enterContext(patch.object(sdk, "server_cli_context_if_selected", return_value=self.context))
        self.entry = targets.selected_owner_target("box")

    def _assert_fixed_recipient_writer(self, *, parent_exists):
        from sandbox.commands.hosting import _write_remote_text
        from sandbox.core._hosting import HostingError
        from tests.subprocess_support import run_test_process
        import stat

        def run(owner, command, *, timeout, input_data):
            return run_test_process(shlex.split(command), input=input_data,
                env={"HOME": str(self.home), "PATH": "/usr/bin:/bin"},
                capture_output=True, timeout=5)

        destination = self.home / "runtime/hosts/project/dev/recipient.txt"
        self.assertEqual(destination.parent.exists(), parent_exists)
        self.assertFalse(destination.exists())
        with patch.object(sdk, "owner_process", side_effect=run):
            _write_remote_text(self.entry, str(destination), "synthetic-private-recipient")
            self.assertEqual(destination.read_text(), "synthetic-private-recipient")
            self.assertEqual(stat.S_IMODE(destination.stat().st_mode), 0o600)
            linked = destination.with_name("linked.txt")
            linked.symlink_to(destination)
            with self.assertRaises(HostingError):
                _write_remote_text(self.entry, str(linked), "unintended-write")
            self.assertEqual(destination.read_text(), "synthetic-private-recipient")
            linked.unlink()
            os.link(destination, linked)
            with self.assertRaises(HostingError):
                _write_remote_text(self.entry, str(linked), "unintended-write")
            self.assertEqual(destination.read_text(), "synthetic-private-recipient")


class OwnerTargetTests(_OwnerTargetFixture):
    def test_only_original_alias_selects_owner_and_no_dict_can_grant_it(self):
        self.assertIsNone(targets.selected_owner_target("different-alias"))
        self.assertFalse(targets.is_owner_target({"owner": self.owner, "local": True}))
        with self.assertRaises(targets.OwnerTargetUnavailable):
            targets.require_owner_target({"local": True})
        self.assertNotIn("ssh", self.entry)
        self.assertNotIn("provisioned", self.entry)

    def test_revocation_after_process_prevents_result_acknowledgement(self):
        def revoke(*args, **kwargs):
            self.current.side_effect = sdk.ServerCLIUnavailable("revoked")
            return subprocess.CompletedProcess([], 0, stdout="ok", stderr="")
        with patch.object(sdk, "owner_process", side_effect=revoke) as run:
            with self.assertRaises(sdk.ServerCLIEffectUnknown):
                self.entry.process("fixed-command")
        run.assert_called_once()

    def test_home_and_delivery_digest_use_current_owner_without_self_ssh(self):
        from sandbox.delivery.context import registration_digest
        from sandbox.core import _remote
        with patch.object(_remote, "remote_ssh_parts", side_effect=AssertionError("self SSH")):
            self.assertEqual(_remote.resolve_sandbox_home(self.entry), str(self.home))
            self.assertEqual(registration_digest(self.entry, "box"), self.entry.identity_digest())
        with self.assertRaises(ValueError):
            registration_digest(self.entry, "different-alias")

    def test_missing_front_door_does_not_default_to_caddy(self):
        with patch.object(sdk, "server_cli_context_if_selected", return_value=replace(self.context,
                target_metadata=MappingProxyType({}))), patch.object(sdk, "validate_owner_current",
                return_value=replace(self.context, target_metadata=MappingProxyType({}))):
            with self.assertRaises(targets.OwnerTargetUnavailable):
                targets.selected_owner_target("box")

    def test_stack_apply_guidance_retains_real_parent_and_original_alias(self):
        from sandbox.commands.hosting import _host_delivery_guidance
        with patch.object(sdk, "local_server_cli_submission_argv", return_value=["fixed-child"]) as child:
            result = _host_delivery_guidance({"project_root": str(self.home),
                "manifest_root": str(self.home / "manifest"), "environment": "dev"},
                "box", request_id="original-apply", source_commit="e" * 40)
        self.assertEqual(result, ["fixed-child"])
        self.assertEqual(child.call_args.kwargs["parent_job_id"], self.context.job_id)
        self.assertEqual(child.call_args.kwargs["request_id"], "original-apply")
        self.assertIn("box", child.call_args.args[1])

    def test_unknown_owner_process_retains_physical_lease_and_cannot_reissue_target(self):
        from sandbox.commands import hosting
        with patch.object(hosting, "_acquire_host_apply_lease", return_value={"token": "held"}), \
                patch.object(hosting, "_release_host_apply_lease") as release, \
                patch.object(sdk, "owner_process", side_effect=sdk.ServerCLIEffectUnknown("unknown")) as process, \
                patch.object(hosting, "_apply_host_unleased", side_effect=lambda *a, **k: self.entry.process("effect")):
            with self.assertRaises(sdk.ServerCLIEffectUnknown):
                hosting._apply_host({}, self.entry, "box", {})
        release.assert_not_called()
        process.assert_called_once()
        with self.assertRaises(sdk.ServerCLIEffectUnknown):
            targets.selected_owner_target("box")

    def test_intended_recipient_environment_uses_anonymous_stdin_not_encoded_argv(self):
        from sandbox.commands.hosting import _write_remote_text
        import base64
        marker = "synthetic-recipient-credential-canary"
        text = "APPLICATION_KEY=" + marker + "\n"
        with patch.object(sdk, "owner_process", return_value=subprocess.CompletedProcess(
                [], 0, stdout=b'{"ok":true,"status":"published"}', stderr=b"")) as process:
            _write_remote_text(self.entry, str(self.home / "runtime/hosts/project/dev/environment.env"), text)
        command = process.call_args.args[1]
        self.assertNotIn(marker, command)
        self.assertNotIn(base64.b64encode(text.encode()).decode(), command)
        frame = process.call_args.kwargs["input_data"]
        self.assertEqual(int.from_bytes(frame[:8], "big"), len(text.encode()))
        self.assertEqual(frame[8:], text.encode())
        self.assertNotIn(marker, repr(self.entry))

    def test_unusable_writer_results_retain_only_fixed_metadata_and_unknown_fence(self):
        from sandbox.commands.hosting import _write_remote_text
        from sandbox.core._hosting import HostingError
        marker = "synthetic-private-diagnostic-canary"
        cases = (
            (2, b"", "empty"),
            (0, marker.encode(), "invalid_json"),
            (1, json.dumps({"ok": False, "status": marker}).encode(), "invalid_shape"),
            (1, b'{"ok":false,"status":"publication_unknown"}', "publication_unknown"),
            (1, json.dumps({"ok": False, "status": "not_published", "extra": marker}).encode(), "invalid_shape"),
            (0, b'{"ok":true,"status":[]}', "invalid_shape"),
            (0, b'{"ok":true,"status":{}}', "invalid_shape"),
            (0, b'{"ok":true,"status":false}', "invalid_shape"),
            (0, b'{"ok":1,"status":"published"}', "invalid_shape"),
            (2, b'{"ok":true,"status":"published"}', "published"),
            (2, b'{"ok":true,"status":"already_current"}', "already_current"),
            (2, b'{"ok":false,"status":"not_published"}', "not_published"),
        )
        for code, stdout, hint in cases:
            with self.subTest(code=code, hint=hint), \
                    patch.object(sdk, "owner_process", return_value=subprocess.CompletedProcess(
                        [], code, stdout=stdout, stderr=marker.encode())), \
                    patch.object(targets, "withhold_owner_completion") as fence:
                with self.assertRaises(HostingError) as caught:
                    _write_remote_text(self.entry, str(self.home / "recipient.txt"), "synthetic-data")
                message = str(caught.exception)
                self.assertIn(f"writer_exit={code}; writer_receipt={hint};", message)
                self.assertNotIn(marker, message)
                self.assertNotIn(str(self.home), message)
                fence.assert_called_once_with(self.entry)

    def test_writer_exit_metadata_is_bounded_and_does_not_clear_unknown_fence(self):
        from sandbox.commands.hosting import _write_remote_text
        from sandbox.core._hosting import HostingError
        for code, hint in ((-255, "-255"), (255, "255"), (-256, "unavailable"),
                           (256, "unavailable"), (None, "unavailable"),
                           (True, "unavailable"), ("private-value", "unavailable")):
            with self.subTest(code=code), patch.object(sdk, "owner_process",
                    return_value=subprocess.CompletedProcess([], code, stdout=b"", stderr=b"")), \
                    patch.object(targets, "withhold_owner_completion") as fence:
                with self.assertRaises(HostingError) as caught:
                    _write_remote_text(self.entry, str(self.home / "recipient.txt"), "synthetic-data")
                self.assertIn(f"writer_exit={hint}; writer_receipt=empty;", str(caught.exception))
                self.assertNotIn("private-value", str(caught.exception))
                fence.assert_called_once_with(self.entry)

    def test_malformed_writer_status_retains_apply_lease(self):
        from sandbox.commands import hosting
        from sandbox.core._hosting import HostingError
        with patch.object(hosting, "_acquire_host_apply_lease", return_value={"token": "held"}), \
                patch.object(hosting, "_release_host_apply_lease") as release, \
                patch.object(sdk, "owner_process", return_value=subprocess.CompletedProcess(
                    [], 0, stdout=b'{"ok":true,"status":[]}', stderr=b"")), \
                patch.object(hosting, "_apply_host_unleased", side_effect=lambda *a, **k:
                    hosting._write_remote_text(self.entry, str(self.home / "recipient.txt"), "synthetic-data")):
            with self.assertRaises(HostingError):
                hosting._apply_host({}, self.entry, "box", {})
        self.assertTrue(targets.owner_effect_unknown(self.entry))
        release.assert_not_called()

    def test_fixed_recipient_writer_persists_only_private_intended_file_and_rejects_links(self):
        self._assert_fixed_recipient_writer(parent_exists=False)


class ServerSelectionTests(_OwnerTargetFixture):
    def setUp(self):
        super().setUp()
        self.source = self.home / "deploy-src/hosts/project"
        self.source.mkdir(parents=True)
        self.compose = self.source / "compose.yml"
        self.compose.write_text("services: {web: {image: synthetic}}\n")
        self.override = self.home / "runtime/hosts/project/dev/compose.override.yml"
        self.override.parent.mkdir(parents=True)
        self.override.write_text("services: {}\n")
        self.lifetime = {"project": "project", "environment": "dev", "kind": "stack",
            "slug": "named", "copy_id": "1234abcd", "commit": "e" * 40,
            "compose_project": "sandbox-host-project-dev", "state": "active", "ports": {}}
        self.summary = {"project": "project", "environment": "dev", "compose_project":
            "sandbox-host-project-dev", "commit": "e" * 40,
            "last_apply": {"status": "succeeded"}, "stack": {"slug": "named", "commit": "e" * 40, "ports": {}}}
        self.state = {"hosts": {"old-alias/project/dev": {}}}
        self.enterContext(patch("sandbox.hosting.lifetime.hoststore.Store.peek",
            side_effect=lambda *a, **k: {"records": [self.lifetime], "invalid": [], "truncated": False}))
        self.enterContext(patch("sandbox.hosting.panel_records.read_server_records",
            side_effect=lambda *a, **k: {"targets": [self.summary], "partial_reasons": []}))
        self.enterContext(patch("sandbox.hosting.recovery.repository.RecoveryRepository.load", side_effect=lambda: self.state))
        self.labels = ["sandbox-host-project-dev", f"{self.compose},{self.override}", str(self.source), "web", "1"]
        self.published_commit = "e" * 40
        def output(owner, command, **kwargs):
            argv = shlex.split(command)
            if "rev-parse" in argv:
                value = self.published_commit if argv[-1] == 'HEAD' else 'a' * 40
            elif 'cat-file' in argv:
                value = 'blob'
            elif 'ls-tree' in argv:
                value = "".join(f"100644 blob {'a' * 40}\t{path}\n"
                                for path in argv[argv.index('--') + 1:])
            elif 'hash-object' in argv:
                value = "\n".join('a' * 40 for _ in argv[argv.index('--') + 1:])
            elif argv[:2] == ["docker", "ps"]:
                value = "f" * (64 if "--no-trunc" in argv else 12)
            elif argv[:2] == ["docker", "inspect"]:
                value = json.dumps(self.labels)
            else:
                value = ""
            return subprocess.CompletedProcess(argv, 0, stdout=value, stderr="")
        self.process = self.enterContext(patch.object(sdk, "owner_process", side_effect=output))
        # A Linux machine running these tests has a real engine socket.
        self.socket = self.enterContext(patch(
            "sandbox.hosting.docker_engine_read.resolve_owner_socket", return_value=None))

    def test_fixed_recipient_writer_persists_only_private_intended_file_and_rejects_links(self):
        self._assert_fixed_recipient_writer(parent_exists=True)

    def test_a_deploy_folder_other_accounts_can_write_to_names_its_fix(self):
        self.source.chmod(0o775)
        with self.assertRaises(targets.OwnerTargetUnavailable) as caught:
            self.entry.push_commits(self.context.project_root, str(self.source), "main")
        message = str(caught.exception)
        self.assertIn("owner source destination is unsafe", message)
        self.assertIn(f"`chmod go-w {self.source}`", message)

    def test_a_source_push_changes_no_file_of_the_checkout(self):
        """Decision 0031: a hosted site runs from the files, which only the reset changes."""
        from tests.subprocess_support import run_test_process
        environment = {"HOME": str(self.home), "PATH": os.environ["PATH"], "GIT_CONFIG_NOSYSTEM": "1",
                       "GIT_CONFIG_GLOBAL": os.devnull, "GIT_AUTHOR_NAME": "t", "GIT_COMMITTER_NAME": "t",
                       "GIT_AUTHOR_EMAIL": "t@example.invalid", "GIT_COMMITTER_EMAIL": "t@example.invalid"}

        def git(root, *argv):
            return run_test_process(["git", "-C", str(root), *argv], env=environment, capture_output=True,
                                    text=True, check=True, timeout=20).stdout.strip()
        self.process.side_effect = lambda _owner, command, *, timeout, input_data=None: run_test_process(
            shlex.split(command), env=environment, capture_output=True, text=True, timeout=20)
        work = self.home / "work"
        work.mkdir()
        self.context = replace(self.context, project_root=str(work))
        self.current.return_value = self.selected_context.return_value = self.context
        self.entry = targets.selected_owner_target("box")
        git(work, "init", "-q", "-b", "main")
        (work / "a.txt").write_text("one\n")
        git(work, "add", ".")
        git(work, "commit", "-qm", "one")
        source = self.source.parent / "other"
        git(self.home, "clone", "-q", str(work), str(source))
        source.chmod(0o755)
        # As `_ensure_host_source` makes it; the deployed branch itself is checked out.
        git(source, "config", "receive.denyCurrentBranch", "updateInstead")
        (work / "a.txt").write_text("two\n")
        git(work, "commit", "-qam", "two")
        sha = self.entry.push_commits(str(work), str(source), "main")
        self.assertEqual(git(source, "rev-parse", "main"), sha)
        self.assertEqual((source / "a.txt").read_text(), "one\n")

    def selected(self):
        return selection.read_owner_exec_selection(self.entry, name="named")

    def bind_original_selector(self):
        digest = "sha256:" + self.selected().fingerprint
        self.context = replace(self.context, target_selector_digest=digest)
        self.current.return_value = self.context
        self.selected_context.return_value = self.context
        self.entry = targets.selected_owner_target("box")
        return digest

    def test_job_selection_reads_the_engine_socket_and_starts_no_docker_command(self):
        from sandbox.hosting import docker_engine_read
        by_command = self.selected()
        self.process.reset_mock()
        self.socket.return_value = "/run/engine.sock"
        names = ("com.docker.compose.project", "com.docker.compose.project.config_files",
                 "com.docker.compose.project.working_dir", "com.docker.compose.service",
                 "com.docker.compose.container-number")
        full_id = "f" * 64
        with patch.object(docker_engine_read, "list_project_containers", return_value=[full_id]) as listed, \
                patch.object(docker_engine_read, "inspect_containers",
                             return_value=[{"labels": dict(zip(names, self.labels))}]):
            by_socket = self.selected()
            self.assertEqual(by_socket, by_command)
            self.assertIs(by_socket.require_current(), by_socket)
            # Docker takes a container named like a short ID before that ID, so
            # only the whole ID may reach docker exec. The selector stays short.
            self.assertEqual(by_socket.services, (("web", 1, "f" * 12),))
            self.assertEqual(shlex.split(by_socket.exec_prefix("web")), ["docker", "exec", "-i", full_id])
            self.assertEqual(listed.call_args.args[:2], ("/run/engine.sock", self.owner.uid))
            # A replaced container is still refused, now from the socket's answer.
            listed.return_value = ["a" * 64]
            with self.assertRaises(TargetRefusal) as refused:
                by_socket.require_current()
            self.assertEqual(refused.exception.reason, "selection_changed")
        self.process.assert_not_called()

    def test_exec_selection_runs_no_git_and_ignores_compose_file_state(self):
        # Fragile-gates finding 3: a follow-generated or hand-edited compose file, or
        # a checkout HEAD that moved, never refuses exec into a running target.
        from sandbox.services.process import ProcessResult
        calls = []
        def run(argv, **kwargs):
            calls.append(argv)
            result = self.process.side_effect(self.owner, shlex.join(argv))
            return ProcessResult(tuple(argv), result.returncode, result.stdout, result.stderr)
        self.published_commit = "a" * 40
        self.compose.write_text('services: {changed: {image: synthetic}}\n')
        with patch.object(sdk, 'read_current_server_owner', return_value=self.owner), \
             patch.object(sdk, 'owner_environment', return_value={"PATH": "/usr/bin:/bin"}), \
             patch('sandbox.services.process.BoundedProcessRunner.run', side_effect=run):
            selected = selection.inspect_server_exec_target(origin_remote_name='box', name='named')
        self.assertEqual(selected['source_commit'], self.summary['commit'])
        self.assertEqual(selected['compose_files'], [str(self.compose), str(self.override)])
        self.assertEqual([argv[0] for argv in calls], ["docker", "docker", "docker"])

    def use_plain_target(self, commit="e" * 40):
        self.lifetime = {"project": "project", "environment": "dev", "kind": "target",
            "slug": None, "copy_id": None, "commit": commit,
            "compose_project": "sandbox-host-project-dev", "state": "active", "ports": {}}
        self.summary["stack"] = None

    def test_plain_target_without_lifetime_record_refuses_as_missing_evidence(self):
        self.use_plain_target()
        self.lifetime = {**self.lifetime, "project": "other"}
        with self.assertRaises(TargetRefusal) as refused:
            selection.read_owner_exec_selection(self.entry, target="project/dev")
        self.assertEqual(refused.exception.code, selection.UNAVAILABLE)
        self.process.assert_not_called()

    def test_classified_plain_target_selects_and_a_moved_checkout_still_selects(self):
        self.use_plain_target()
        selected = selection.read_owner_exec_selection(self.entry, target="project/dev")
        self.assertEqual(selected.target.label, "project/dev")
        self.assertEqual(selected.services, (("web", 1, "f" * 12),))
        self.assertIsNone(selected.copy_id)
        self.summary["commit"], self.published_commit = "a" * 40, "b" * 40
        moved = selection.read_owner_exec_selection(self.entry, target="project/dev")
        self.assertEqual((moved.source_commit, moved.fingerprint), ("a" * 40, selected.fingerprint))
        # A failed apply of a new commit leaves the old one running: name that one.
        self.summary["last_apply"] = {"status": "failed"}
        self.assertEqual(selection.read_owner_exec_selection(self.entry, target="project/dev").source_commit,
                         "e" * 40)

    def store_runner(self):
        from sandbox.hosting.lifetime import hoststore
        calls = []
        def run(command, payload):
            calls.append(json.loads(payload))
            return subprocess.CompletedProcess([], 0, stdout=json.dumps(
                hoststore.handle(json.loads(payload), str(self.home), free_paths=())), stderr="")
        return run, calls

    def write_server_summary(self, commit):
        (self.override.parent / "summary.json").write_text(json.dumps({**self.summary, "commit": commit}))
        self.summary["commit"] = self.published_commit = commit

    def stored_lifetime(self):
        from sandbox.hosting.lifetime import hoststore
        return hoststore.handle({"op": "list", "now": hoststore.to_rfc3339(1_800_000_000)},
            str(self.home), free_paths=())["result"]["records"]

    def test_succeeded_apply_refreshes_a_classified_plain_target_for_selection(self):
        from sandbox.commands import hosting
        from sandbox.hosting.lifetime import client as lifetime_client
        run, calls = self.store_runner()
        caller = {"label": "owner", "controller": "a" * 32}
        self.use_plain_target()
        self.write_server_summary("e" * 40)
        lifetime_client.StoreClient(run, caller).call(
            "classify", project="project", environment="dev", lifetime="hosted")
        self.lifetime = self.stored_lifetime()[0]
        first = selection.read_owner_exec_selection(self.entry, target="project/dev")
        # A later server-side apply at a new commit: exec still selects the running target.
        self.write_server_summary("a" * 40)
        self.assertEqual(selection.read_owner_exec_selection(self.entry, target="project/dev").source_commit,
                         "a" * 40)
        validated = {"project": "project", "environment": "dev"}
        with patch.object(lifetime_client, "ssh_runner", return_value=run):
            hosting._record_target_apply(self.entry, validated, {"commit": "a" * 40})
        self.assertEqual(calls[-1]["op"], "record_apply")
        self.lifetime = self.stored_lifetime()[0]
        self.assertEqual((self.lifetime["commit"], self.lifetime["lifetime"]), ("a" * 40, "hosted"))
        refreshed = selection.read_owner_exec_selection(self.entry, target="project/dev")
        self.assertEqual(refreshed.source_commit, "a" * 40)
        # The selector binds the running containers, which this fixture keeps.
        self.assertEqual(refreshed.fingerprint, first.fingerprint)

    def test_apply_of_an_unclassified_or_stack_target_creates_no_lifetime_record(self):
        from sandbox.commands import hosting
        from sandbox.hosting.lifetime import client as lifetime_client
        run, calls = self.store_runner()
        self.use_plain_target()
        self.write_server_summary("a" * 40)
        with patch.object(lifetime_client, "ssh_runner", return_value=run):
            hosting._record_target_apply(self.entry, {"project": "project", "environment": "dev"},
                                         {"commit": "a" * 40})
            hosting._record_target_apply(self.entry, {"project": "project", "environment": "dev",
                                         "stack": {"slug": "named"}}, {"commit": "a" * 40})
        self.assertEqual([call["op"] for call in calls], ["record_apply"])
        self.assertEqual(self.stored_lifetime(), [])

    def test_server_inventory_resolves_without_local_history_and_uses_actual_alias_keys(self):
        with patch("sandbox.hosting.stack_registry.read", side_effect=AssertionError("local registry")), \
                patch("sandbox.core._hosting.load_host_state", side_effect=AssertionError("local history")):
            result = self.selected()
        self.assertEqual(result.target.label, "project/dev")
        self.assertEqual(result.copy_id, "1234abcd")
        self.assertEqual(result.native_keys, ("box/project/dev", "old-alias/project/dev"))
        self.assertFalse(any(".Config.Env" in call.args[1] for call in self.process.call_args_list))

    def test_owner_exec_prepare_uses_selected_server_manifest_without_laptop_history(self):
        from sandbox.commands import host_exec
        self.bind_original_selector()
        args = Namespace(remote="box", name="named", target=None, environment=None,
            project_dir="/unrelated/controller", exec_argv=["id", "-un"], service="web", timeout=30, json=True)
        with patch("sandbox.hosting.stack_registry.read", side_effect=AssertionError("local registry")), \
                patch("sandbox.core._hosting.load_host_state", side_effect=AssertionError("local history")), \
                patch.object(host_exec, "_deployed_services", side_effect=AssertionError("runtime env rendering")):
            request, entry, prefix = host_exec._prepare(args)
        self.assertIsNotNone(request.owner_selection)
        self.assertEqual(request.target.project, "project")
        self.assertEqual(shlex.split(prefix), ["docker", "exec", "-i", "f" * 64])
        self.assertNotIn("environment.env", prefix)
        self.assertIs(type(entry), targets.OwnerHostTarget)

    def test_owner_exec_without_original_selector_refuses_before_metadata_or_effects(self):
        from sandbox.commands import host_exec
        args = Namespace(remote="box", name="named", target=None, environment=None,
            exec_argv=["id"], service="web", timeout=30, json=True)
        with self.assertRaises(host_exec.ExecRefusal) as refusal:
            host_exec._prepare(args)
        self.assertEqual(refusal.exception.code, "server_cli_target_binding_unavailable")
        self.process.assert_not_called()

    def test_held_exec_contends_with_actual_native_alias_locks(self):
        from sandbox.commands import host_exec
        from sandbox.hosting.recovery.repository import RecoveryRepository
        repository = RecoveryRepository(self.home / "hosts.json", self.home / "native-locks")
        self.bind_original_selector()
        selected = selection.read_owner_exec_selection(self.entry, name="named",
            expected_selector_digest=self.context.target_selector_digest)
        request = host_exec.ExecRequest(selected.target, "web", ("id",), owner_selection=selected)
        lease = {"path": str(self.home / "lease"), "token": "a" * 32, "owner": "b" * 32}
        with patch("sandbox.hosting.recovery.repository.RecoveryRepository", return_value=repository), \
                patch("sandbox.hosting.target_lease.acquire", return_value=lease) as acquire:
            with host_exec._execution_scope(request, self.entry):
                for key in selected.native_keys:
                    with self.assertRaises(TimeoutError), repository.effect_lock(key, timeout_seconds=0):
                        self.fail("native alias was not held")
            acquire.assert_called_once()
        # The same actual native locks become available after complete exit.
        for key in selected.native_keys:
            with repository.effect_lock(key, timeout_seconds=0):
                pass
        self.assertTrue(self.process.call_args.args[1].endswith(" release"))

    def test_exec_on_a_target_an_apply_holds_is_busy_not_a_transport_failure(self):
        # Apply history no longer refuses at selection; the apply's held lock does.
        from sandbox.commands import host_exec
        from sandbox.hosting.recovery.repository import RecoveryRepository
        repository = RecoveryRepository(self.home / "hosts.json", self.home / "native-locks")
        self.bind_original_selector()
        selected = selection.read_owner_exec_selection(self.entry, name="named",
            expected_selector_digest=self.context.target_selector_digest)
        request = host_exec.ExecRequest(selected.target, "web", ("id",), owner_selection=selected)
        with patch("sandbox.hosting.recovery.repository.RecoveryRepository", return_value=repository), \
                patch("sandbox.hosting.target_lease.acquire") as acquire, \
                repository.effect_lock(selected.native_keys[-1], timeout_seconds=0):
            with self.assertRaises(host_exec.ExecRefusal) as refused:
                with host_exec._execution_scope(request, self.entry):
                    self.fail("ran while an apply held the target")
            acquire.assert_not_called()
        self.assertEqual((refused.exception.code, refused.exception.exit_code),
                         ("host_target_busy", host_exec.host_exec.EXIT_REFUSAL))

    def test_native_exit_failure_does_not_retire_physical_fence(self):
        from sandbox.commands import host_exec
        from sandbox.hosting.recovery.repository import RecoveryRepository
        from contextlib import contextmanager
        self.bind_original_selector()
        selected = selection.read_owner_exec_selection(self.entry, name="named",
            expected_selector_digest=self.context.target_selector_digest)
        request = host_exec.ExecRequest(selected.target, "web", ("id",), owner_selection=selected)
        @contextmanager
        def broken_exit(*args, **kwargs):
            yield
            raise OSError("synthetic native unlock failure")
        repository = RecoveryRepository(self.home / "hosts.json", self.home / "native-locks")
        with patch.object(repository, "effect_lock", side_effect=broken_exit), \
                patch("sandbox.hosting.recovery.repository.RecoveryRepository", return_value=repository), \
                patch("sandbox.hosting.target_lease.acquire", return_value={
                    "path": "synthetic", "token": "a" * 32, "owner": "b" * 32}), \
                self.assertRaises(OSError):
            with host_exec._execution_scope(request, self.entry):
                pass
        self.assertFalse(any(call.args[1].endswith(" release") for call in self.process.call_args_list))

    def test_byte_emitter_publishes_only_metadata_after_entire_held_scope(self):
        from sandbox.commands import host_exec
        from sandbox.hosting.recovery.repository import RecoveryRepository
        from contextlib import contextmanager
        self.bind_original_selector()
        args = Namespace(remote="box", name="named", target=None, environment=None,
            exec_argv=["synthetic"], service="web", timeout=30, json=True, exec_capture_artifacts=True)
        outcome = host_exec.host_exec.ExecOutcome(0, "ok", 1, stdout=b"\x00\xff" + b"AIza" + b"A" * 40)
        metadata = {"ok": True, "code": "ok", "exit_code": 0,
                    "capture": {"contract": "job.server-cli.capture-artifact.v1"}}
        events = []
        custody = Mock()
        def prepare():
            events.append("prepare")
            return custody
        def publish(actual):
            self.assertIs(actual, outcome)
            self.assertEqual(events, ["prepare", "run", "scope_exited"])
            events.append("publish")
            return metadata
        custody.publish.side_effect = publish
        actual_scope = host_exec._execution_scope
        @contextmanager
        def scope(request, entry):
            with actual_scope(request, entry) as scoped:
                yield scoped
            events.append("scope_exited")
        def run(*args, **kwargs):
            events.append("run")
            return outcome
        repository = RecoveryRepository(self.home / "hosts.json", self.home / "native-locks")
        audit = Mock()
        audit.__enter__ = Mock(return_value=audit)
        audit.__exit__ = Mock(return_value=False)
        output = io.StringIO()
        with patch("sandbox.application.server_cli_capture.prepare_server_cli_capture", side_effect=prepare), \
                patch.object(host_exec, "_execution_scope", side_effect=scope), \
                patch.object(host_exec.host_exec, "run", side_effect=run), \
                patch.object(host_exec.host_exec, "AuditLog", return_value=audit), \
                patch.object(sdk, "owner_command_args", return_value=["synthetic"]), \
                patch.object(sdk, "owner_environment", return_value={"PATH": "/usr/bin:/bin"}), \
                patch("sandbox.hosting.recovery.repository.RecoveryRepository", return_value=repository), \
                patch("sandbox.hosting.target_lease.acquire", return_value={
                    "path": "synthetic", "token": "a" * 32, "owner": "b" * 32}), redirect_stdout(output):
            host_exec.cmd_host_exec(args)
        self.assertEqual(json.loads(output.getvalue()), metadata)
        self.assertNotIn("stdout", output.getvalue())
        self.assertNotIn("AIza", output.getvalue())
        self.assertEqual(events[-1], "publish")
        custody.close.assert_called_once()
        audit.write.assert_called_once()

    def test_byte_emitter_cleanup_failure_closes_custody_without_publishing(self):
        from sandbox.commands import host_exec
        from contextlib import contextmanager
        self.bind_original_selector()
        args = Namespace(remote="box", name="named", target=None, environment=None,
            exec_argv=["synthetic"], service="web", timeout=30, json=True, exec_capture_artifacts=True)
        @contextmanager
        def failed_cleanup(request, entry):
            yield request
            raise RuntimeError("synthetic cleanup uncertainty")
        custody = Mock()
        audit = Mock()
        audit.__enter__ = Mock(return_value=audit)
        audit.__exit__ = Mock(return_value=False)
        output = io.StringIO()
        with patch("sandbox.application.server_cli_capture.prepare_server_cli_capture", return_value=custody), \
                patch.object(host_exec, "_execution_scope", side_effect=failed_cleanup), \
                patch.object(host_exec.host_exec, "run", return_value=host_exec.host_exec.ExecOutcome(
                    0, "ok", 1, stdout=b"synthetic private output")), \
                patch.object(host_exec.host_exec, "AuditLog", return_value=audit), \
                patch.object(sdk, "owner_command_args", return_value=["synthetic"]), \
                patch.object(sdk, "owner_environment", return_value={"PATH": "/usr/bin:/bin"}), \
                redirect_stdout(output), self.assertRaises(SystemExit) as failure:
            host_exec.cmd_host_exec(args)
        self.assertEqual(failure.exception.code, host_exec.host_exec.EXIT_TRANSPORT)
        self.assertEqual(json.loads(output.getvalue())["code"], "host_exec_capture_unavailable")
        self.assertNotIn("synthetic private output", output.getvalue())
        custody.publish.assert_not_called()
        custody.close.assert_called_once()

    def run_owner_exec(self, *, seconds_left, timeout=300, capture_artifacts=False, acquire=None, run=None):
        """cmd_host_exec on the owner path; returns (exit, output, acquire mock, run mock, audit)."""
        from sandbox.commands import host_exec
        from sandbox.hosting import target_lease
        from sandbox.hosting.recovery.repository import RecoveryRepository
        self.bind_original_selector()
        self.context = replace(self.context, deadline_at=(
            datetime.now(timezone.utc) + timedelta(seconds=seconds_left)).isoformat())
        self.current.return_value = self.context
        self.selected_context.return_value = self.context
        self.entry = targets.selected_owner_target("box")
        args = Namespace(remote="box", name="named", target=None, environment=None,
            exec_argv=["true"], service="web", timeout=timeout, json=True,
            exec_capture_artifacts=capture_artifacts)
        audit = Mock()
        audit.__enter__ = Mock(return_value=audit)
        audit.__exit__ = Mock(return_value=False)
        repository = RecoveryRepository(self.home / "hosts.json", self.home / "native-locks")
        output = io.StringIO()
        code = 0
        with patch("sandbox.hosting.target_lease.acquire", side_effect=acquire,
                   wraps=None if acquire else target_lease.acquire) as acquired, \
                patch.object(host_exec.host_exec, "run", side_effect=run or (
                    lambda *a, **k: host_exec.host_exec.ExecOutcome(0, "ok", 1))) as ran, \
                patch.object(host_exec.host_exec, "AuditLog", return_value=audit), \
                patch.object(sdk, "owner_command_args", side_effect=lambda owner, command: ["sh", "-c", command]), \
                patch.object(sdk, "owner_environment", return_value={"PATH": "/usr/bin:/bin"}), \
                patch("sandbox.application.server_cli_capture.prepare_server_cli_capture", return_value=Mock()), \
                patch("sandbox.hosting.recovery.repository.RecoveryRepository", return_value=repository), \
                redirect_stdout(output):
            try:
                host_exec.cmd_host_exec(args)
            except SystemExit as exit_:
                code = exit_.code
        return code, output.getvalue(), acquired, ran, audit

    def test_owner_exec_without_time_to_release_refuses_before_taking_the_lease(self):
        from sandbox.hosting import target_lease
        code, output, acquired, ran, audit = self.run_owner_exec(seconds_left=20, timeout=30)
        self.assertEqual(code, 1)
        payload = json.loads(output)
        self.assertEqual(payload["code"], "host_exec_timeout")
        self.assertIn("nothing ran", payload["error"])
        acquired.assert_not_called()
        ran.assert_not_called()
        self.assertFalse(any(" acquire" in call.args[1] for call in self.process.call_args_list))
        self.assertFalse(Path(target_lease.lease_path(str(self.home), "project", "dev")).exists())
        audit.write.assert_called_once()

    def test_owner_exec_clamps_the_command_timeout_to_the_time_left(self):
        code, output, acquired, ran, _ = self.run_owner_exec(seconds_left=100, timeout=300)
        self.assertEqual(code, 0)
        acquired.assert_called_once()
        request = ran.call_args.args[1]
        argv = shlex.split(ran.call_args.args[0][-1])
        self.assertEqual(argv[:2], ["timeout", "--kill-after=10"])
        self.assertEqual(int(argv[2]), request.timeout_seconds)
        # 100 s left less the 10 s kill grace and 15 s lease release.
        self.assertLessEqual(request.timeout_seconds, 75)
        self.assertGreaterEqual(request.timeout_seconds, 72)
        self.assertEqual(json.loads(output)["code"], "ok")

    def test_a_command_stopped_at_its_limit_says_so_and_exits_like_timeout(self):
        # Feedback 41c4f482: this was reported as host_exec_capture_unavailable, exit 255.
        from sandbox.commands import host_exec
        for name, exit_code in (("TIMED_OUT", 124), ("WATCHDOG_EXPIRED", 124), ("INTERRUPTED", 130)):
            stopped = getattr(host_exec.host_exec, name)
            for capture in (False, True):
                with self.subTest(code=stopped, capture_artifacts=capture):
                    code, output, _, _, audit = self.run_owner_exec(seconds_left=300, timeout=30,
                        capture_artifacts=capture,
                        run=lambda *a, **k: host_exec.host_exec.ExecOutcome(exit_code, stopped, 1))
                    payload = json.loads(output)
                    self.assertEqual((code, payload["code"]), (exit_code, stopped))
                    self.assertIn("ran in part", payload["error"])
                    self.assertEqual(audit.write.call_args.args[1].code, stopped)
                    # The lease stays, as before: the command's processes may outlive it.
                    commands = [" ".join(map(str, call.args[1:])) for call in self.process.call_args_list]
                    self.assertTrue(any(" acquire" in command for command in commands))
                    self.assertFalse(any(" release" in command for command in commands))

    def test_output_that_could_not_be_kept_still_tells_the_commands_exit(self):
        from sandbox.commands import host_exec
        code, output, _, _, _ = self.run_owner_exec(seconds_left=300, timeout=30, capture_artifacts=True,
            run=lambda *a, **k: (setattr(self.current, "side_effect", OSError("private")),
                                 host_exec.host_exec.ExecOutcome(7, "host_exec_failed", 1))[1])
        payload = json.loads(output)
        self.assertEqual((code, payload["code"]), (255, "host_exec_capture_unavailable"))
        self.assertIn("ended with exit 7", payload["error"])
        self.assertNotIn("private", output)

    def test_owner_exec_keeps_a_timeout_that_already_fits(self):
        code, _, acquired, ran, _ = self.run_owner_exec(seconds_left=300, timeout=30)
        self.assertEqual(code, 0)
        self.assertEqual(ran.call_args.args[1].timeout_seconds, 30)
        self.assertIn("timeout --kill-after=10 30 env", ran.call_args.args[0][-1])

    def test_a_held_lease_is_target_busy_not_a_transport_failure(self):
        from sandbox.hosting import target_lease
        held = target_lease.LeaseHeld("another controller holds this target's lease (since unix time 1)")
        for capture in (False, True):
            with self.subTest(capture_artifacts=capture):
                code, output, _, ran, audit = self.run_owner_exec(
                    seconds_left=300, timeout=30, capture_artifacts=capture, acquire=held)
                self.assertEqual(code, 1)
                payload = json.loads(output)
                self.assertEqual(payload["code"], "host_target_busy")
                self.assertIn("nothing ran", payload["error"])
                ran.assert_not_called()
                self.assertEqual(audit.write.call_args.args[1].code, "host_target_busy")

    def hold_lease(self, holder):
        """A real lease file and lock on this target, held by ``holder`` five minutes ago."""
        from sandbox.hosting import target_lease
        path = Path(target_lease.lease_path(str(self.home), "project", "dev"))
        path.parent.mkdir(mode=0o700, exist_ok=True)
        os.close(os.open(str(path) + ".lock", os.O_WRONLY | os.O_CREAT, 0o600))
        since = int((datetime.now(timezone.utc) - timedelta(minutes=5)).timestamp())
        os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600))
        path.write_text(f"{'a' * 32} {holder} {since}\n")
        return path

    def ended_exec_registry(self, job_id):
        from sandbox.application import server_cli_exec_recovery as recovery
        now = datetime.now(timezone.utc)
        # A top-level exec job that failed by itself (its command reached its own
        # --timeout), as the supervisor records it.
        row = {"job_id": job_id, "kind": "server-cli", "target_kind": "local", "lifecycle": "failed",
            "parent_job_id": None,
            "started_at": (now - timedelta(minutes=10)).isoformat(), "finished_at": (now - timedelta(minutes=1)).isoformat(),
            "result_json": json.dumps({"owned_work_stopped": True, "stop_error": None, "owned_descendants": []}),
            "execution_policy_provenance_json": json.dumps({"server_cli.exec_target": "project/dev"}),
            "process": {"supervisor_start_identity": "supervisor-start", "child_start_identity": "child-start"}}
        registry = Mock()
        registry.list.return_value = [row]
        registry.snapshot.return_value = row
        registry.children.return_value = []
        self.enterContext(patch.object(recovery, "_registry", return_value=registry))
        self.enterContext(patch.object(recovery, "_ceased", return_value={}))
        return recovery.exec_lease_owner(job_id)

    def test_the_lease_of_an_ended_stopped_exec_job_is_taken_over_and_audited(self):
        from sandbox.hosting import target_lease
        ended = "1" * 32
        path = self.hold_lease(self.ended_exec_registry(ended))
        held = target_lease.LeaseHeld("another controller holds this target's lease (since unix time 1)")
        code, output, _, ran, audit = self.run_owner_exec(seconds_left=300, timeout=30, acquire=held)
        self.assertEqual(code, 0, output)
        self.assertEqual(json.loads(output)["code"], "ok")
        ran.assert_called_once()
        audit.write_lease_takeover.assert_called_once()
        self.assertEqual(audit.write_lease_takeover.call_args.kwargs,
                         {"previous_job_id": ended, "job_id": self.context.job_id})
        token, holder, _ = path.read_text().split()
        self.assertEqual(holder, hashlib.sha256(
            ("server-cli-exec:" + self.context.job_id).encode()).hexdigest()[:32])
        release = self.process.call_args_list[-1].args[1]
        self.assertTrue(release.endswith(" release"))
        self.assertIn(token, release)

    def test_an_apply_lease_is_never_taken_over(self):
        from sandbox.hosting import target_lease
        self.ended_exec_registry("1" * 32)
        path = self.hold_lease("c" * 32)  # an apply's random controller id
        before = path.read_text()
        held = target_lease.LeaseHeld("another controller holds this target's lease (since unix time 1)")
        code, output, _, ran, audit = self.run_owner_exec(seconds_left=300, timeout=30, acquire=held)
        self.assertEqual(code, 1)
        payload = json.loads(output)
        self.assertEqual(payload["code"], "host_target_busy")
        self.assertIn("removed by hand", payload["error"])
        ran.assert_not_called()
        audit.write_lease_takeover.assert_not_called()
        self.assertEqual(path.read_text(), before)

    def test_a_deadline_expiry_inside_the_scope_is_a_timeout_not_a_transport_failure(self):
        expired = getattr(sdk, "ServerCLIDeadlineExpired", sdk.ServerCLIUnavailable)
        for capture in (False, True):
            with self.subTest(capture_artifacts=capture):
                code, output, _, _, audit = self.run_owner_exec(seconds_left=300, timeout=30,
                    capture_artifacts=capture, run=expired("retained server CLI job deadline expired"))
                self.assertEqual(code, 124)
                payload = json.loads(output)
                self.assertEqual(payload["code"], "host_exec_timeout")
                self.assertIn("before any replay", payload["error"])
                self.assertEqual(audit.write.call_args.args[1].code, "host_exec_timeout")

    def test_an_unknown_failure_inside_the_scope_stays_a_transport_failure(self):
        code, output, _, _, _ = self.run_owner_exec(seconds_left=300, timeout=30,
            run=RuntimeError("synthetic unknown failure"))
        self.assertEqual(code, 255)
        self.assertEqual(json.loads(output)["code"], "host_exec_transport_failed")

    def test_owner_exec_refuses_a_service_without_a_unique_first_container(self):
        selected = self.selected()
        with self.assertRaises(TargetRefusal):
            selected.exec_prefix("another-service")
        self.labels[4] = "2"
        selected = self.selected()
        with self.assertRaises(TargetRefusal):
            selected.exec_prefix("web")

    def test_apply_status_and_recovery_fences_never_refuse_exec(self):
        # The physical target lease still serializes exec with an apply or destroy.
        baseline = self.selected()
        for status in ("unverified", "failed", "applying"):
            self.summary["last_apply"]["status"] = status
            with self.subTest(status=status):
                self.assertEqual(self.selected(), baseline)
        self.summary["last_apply"]["status"] = "succeeded"
        self.state["hosts"]["old-alias/project/dev"]["recovery_uncertainty"] = {"unknown": True}
        self.assertEqual(self.selected().fingerprint, baseline.fingerprint)
        from sandbox.hosting.state_partition.layout import HostState
        state = HostState(self.state)
        state.unreadable = frozenset({"opaque-damaged-key"})
        self.state = state
        self.assertEqual(self.selected().fingerprint, baseline.fingerprint)

    def test_a_target_being_destroyed_or_reaped_still_refuses_without_execution(self):
        for field, value in (("state", "reaping"), ("reap_run", "r-1")):
            self.lifetime[field] = value
            with self.subTest(field=field), self.assertRaises(TargetRefusal) as refused:
                self.selected()
            self.assertEqual((refused.exception.code, refused.exception.reason),
                             ("host_target_busy", "lifetime_not_active"))
            self.lifetime[field] = "active" if field == "state" else None
        self.process.assert_not_called()

    def test_changed_copy_or_compose_project_label_cannot_reuse_selector(self):
        result = self.selected()
        self.lifetime["copy_id"] = "abcd1234"
        with self.assertRaises(TargetRefusal):
            result.require_current()
        self.lifetime["copy_id"] = "1234abcd"
        self.labels[0] = "sandbox-host-other-dev"
        with self.assertRaises(TargetRefusal):
            self.selected()

    def test_original_and_published_subtree_revisions_are_distinct_bindings(self):
        self.summary["commit"] = self.published_commit = "a" * 40
        selected = self.selected()
        self.assertEqual(selected.source_commit, "a" * 40)
        self.assertEqual(selected.source_origin_commit, "e" * 40)

    def test_expected_snapshot_digest_is_revalidated_at_held_consumption(self):
        observed = self.selected()
        expected = "sha256:" + observed.fingerprint
        current = selection.read_owner_exec_selection(self.entry, name="named",
            expected_selector_digest=expected)
        current.require_current()
        self.lifetime["copy_id"] = "abcd1234"
        with self.assertRaises(TargetRefusal) as refusal:
            current.require_current()
        self.assertEqual(refusal.exception.code, "host_server_target_changed")
        with self.assertRaises(TargetRefusal):
            selection.read_owner_exec_selection(self.entry, name="named", expected_selector_digest="bad")

    def test_prepare_consumes_selector_only_from_genuine_retained_context(self):
        from sandbox.commands import host_exec
        observed = self.selected()
        args = Namespace(remote="box", name="named", target=None, environment=None,
            project_dir="/unrelated/controller", exec_argv=["id", "-un"], service="web", timeout=30, json=True)
        expected = "sha256:" + observed.fingerprint
        self.context = replace(self.context, target_selector_digest=expected)
        self.current.return_value = self.context
        with patch.object(sdk, "server_cli_context_if_selected", return_value=self.context):
            self.entry = targets.selected_owner_target("box")
            request, _, _ = host_exec._prepare(args)
        self.assertEqual(request.owner_selection.expected_selector_digest, expected)
        self.lifetime["copy_id"] = "abcd1234"
        with patch.object(sdk, "server_cli_context_if_selected", return_value=self.context), \
                self.assertRaises(TargetRefusal) as refused:
            host_exec._prepare(args)
        self.assertEqual(refused.exception.code, "host_server_target_changed")

    def test_metadata_inspection_cannot_issue_execution_selection_or_serialize_owner_proof(self):
        reader = getattr(sdk, "read_current_server_owner", None)
        if reader is None:
            self.skipTest("public SDK owner metadata reader not assembled in this snapshot")
        from sandbox.services.process import ProcessResult
        def run(argv, **kwargs):
            result = self.process.side_effect(self.owner, shlex.join(argv))
            return ProcessResult(tuple(argv), result.returncode, result.stdout, result.stderr)
        with patch.object(sdk, "read_current_server_owner", return_value=self.owner), \
                patch.object(sdk, "owner_environment", return_value={"PATH": "/usr/bin:/bin"}), \
                patch("sandbox.services.process.BoundedProcessRunner.run", side_effect=run), \
                patch.object(targets, "require_owner_target", side_effect=AssertionError("metadata is not a job grant")):
            result = selection.inspect_server_exec_target(origin_remote_name="box", name="named")
        self.assertEqual(result["copy_id"], "1234abcd")
        self.assertEqual(result["target_identity"], self.owner.target_identity)
        self.assertEqual(result["source_origin_commit"], "e" * 40)
        self.assertNotIn("owner", result)
        self.assertIsInstance(json.loads(json.dumps(result)), dict)
        with self.assertRaises(targets.OwnerTargetUnavailable):
            targets.require_owner_target(result)

    def test_multiple_compose_files_are_reported_from_labels(self):
        extra = self.source / "compose.extra.yml"
        self.labels = ["sandbox-host-project-dev", f"{self.compose},{extra},{self.override}",
                       str(self.source), "web", "1"]
        self.assertEqual(self.selected().compose_files, (str(self.compose), str(extra), str(self.override)))
        for bad in (None, "", "relative/compose.yml", f"{self.compose},{self.compose}"):
            self.labels[1] = bad
            with self.subTest(label=bad), self.assertRaises(TargetRefusal) as refused:
                self.selected()
            self.assertEqual(refused.exception.reason, "container_label_mismatch")

    def test_an_unreadable_recovery_file_never_breaks_exec(self):
        with patch("sandbox.hosting.recovery.repository.RecoveryRepository.load",
                   side_effect=ValueError("malformed hosts.json")):
            self.assertEqual(self.selected().native_keys, ("box/project/dev",))


class SubmissionBoundaryTests(unittest.TestCase):
    def test_missing_job_outcome_fences_original_request_and_no_new_stack_effects(self):
        # An unsettled submission stays fenced while its outcome cannot be
        # established: a recorded job the registry does not show, more than
        # one admission under its request id, or an unreadable registry.
        unsettled = ({"status": "acceptance_unknown"}, {"status": "submission_failed"},
                     {"status": "submitting", "submitted_at": 0})
        cases = ([({"job_id": "d" * 32}, [])] + [(last, ["e" * 32, "f" * 32]) for last in unsettled]
                 + [(last, ["e" * 32]) for last in unsettled])  # one row whose job cannot be viewed
        with patch.object(host_stack, "job_view", return_value=None):
            for last, rows in cases:
                with self.subTest(last=last), patch.object(host_stack, "_jobs_for_request", return_value=rows), \
                        self.assertRaises(host_stack.StackCommandError) as caught:
                    host_stack._refuse_if_active({"slug": "old", "last_apply": {"request_id": "original", **last}})
                self.assertEqual(caught.exception.code, host_stack.SUBMISSION_UNKNOWN)
            unreadable = host_stack.JobStateUnavailable("unreadable")
            for last in unsettled:
                with self.subTest(last=last, registry="unreadable"), \
                        patch.object(host_stack, "_jobs_for_request", side_effect=unreadable), \
                        self.assertRaises(host_stack.StackCommandError) as caught:
                    host_stack._refuse_if_active({"slug": "old", "last_apply": {"request_id": "original", **last}})
                self.assertEqual(caught.exception.code, host_stack.SUBMISSION_UNKNOWN)
            # Fable 1118 [1]: no admission row and no job in its worktrees means
            # the original request was never accepted, so it no longer fences.
            for last in unsettled:
                with self.subTest(last=last, registry="no row"), \
                        patch.object(host_stack, "_jobs_for_request", return_value=[]), \
                        patch.object(host_stack, "_job_running_from", return_value=False):
                    host_stack._refuse_if_active({"slug": "old", "last_apply": {"request_id": "original", **last}})

    def test_malformed_acceptance_is_unknown_and_never_returns_output(self):
        marker = "synthetic-untrusted-stdout-marker"
        with patch.object(host_stack.subprocess, "run", return_value=subprocess.CompletedProcess(
                [], 0, stdout=marker, stderr=marker)) as run:
            with self.assertRaises(host_stack.StackCommandError) as caught:
                host_stack._submit(["synthetic-job-start"])
        self.assertEqual(caught.exception.code, host_stack.SUBMISSION_UNKNOWN)
        self.assertNotIn(marker, str(caught.exception))
        self.assertNotIn("XSPEED_JEV_API_KEY", run.call_args.kwargs["env"])
