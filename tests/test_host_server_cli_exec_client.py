"""Normal CLI composition; SDK ports are synthetic and no job is submitted."""
from argparse import Namespace
from contextlib import redirect_stdout, redirect_stderr
from datetime import datetime, timedelta, timezone
import io
import itertools
import json
import os
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from sandbox.application import server_cli as sdk
from sandbox.application import server_cli_exec as execute
from sandbox.hosting import server_cli_dispatch as dispatch
from sandbox.hosting import server_cli_exec_client as client


class ClientFixture:
    def setUp(self):
        self.args = Namespace(action="exec", remote="box", name="named", target=None,
            environment=None, project_dir="/not/a/local/checkout", service="web",
            exec_argv=["printf", "--", "hello"], timeout=30, json=True,
            request_id="original-exec", _server_cli_argv=("host", "exec", "--remote", "box",
                "--name", "named", "--service", "web", "--", "printf", "--", "hello"))
        self.context = self.enterContext(patch.object(sdk, "server_cli_context_if_selected", return_value=None))
        self.lookup = self.enterContext(patch("sandbox.core._remote.get_remote", return_value={
            "joined": True, "control_transport": "tailscale"}))
        self.observe = self.enterContext(patch(
            "sandbox.application.server_cli_targets.observe_server_cli_target", return_value={"synthetic": True}))
        self.receipt = {"job_id": "a" * 32, "request_id": "original-exec",
            "execution_policy": {"provenance": {"server_cli.absolute_deadline_at":
                (datetime.now(timezone.utc) + timedelta(seconds=30)).isoformat()}}}
        self.installed = object()
        self.capabilities = self.enterContext(patch.object(execute, "read_exec_capabilities_beside",
            return_value=self.installed))
        self.submit = self.enterContext(patch.object(execute, "submit_server_cli_exec", return_value=self.receipt))
        self.outcome = {"ok": True, "code": "ok", "exit_code": 0,
            "remote": "box", "target": "project/dev", "service": "web", "duration_ms": 1,
            "stdout_bytes": b"hello\n", "stderr_bytes": b"", "output_encoding": "artifact-bytes",
            "stdout_truncated": False, "stderr_truncated": False}
        self.read = self.enterContext(patch.object(execute, "read_server_cli_exec_result",
            return_value={"status": "succeeded", "result": self.outcome}))
        self.enterContext(patch("sandbox.hosting.host_exec.stdin_source", return_value=-3))
        self.sleep = self.enterContext(patch.object(client.time, "sleep"))
        self.enterContext(patch("sandbox.core._hosting.load_host_state", side_effect=AssertionError("local history")))
        self.enterContext(patch("sandbox.hosting.stack_registry.read", side_effect=AssertionError("local registry")))
        self.legacy_submit = self.enterContext(patch.object(sdk, "dispatch_server_cli",
            side_effect=AssertionError("source staging")))

    def invoke(self):
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertTrue(dispatch.dispatch_host_if_selected(self.args))
        return json.loads(output.getvalue())

    def run_failure(self):
        output = io.StringIO()
        with redirect_stdout(output), self.assertRaises(SystemExit) as failure:
            dispatch.dispatch_host_if_selected(self.args)
        return json.loads(output.getvalue()), failure.exception.code


class ExecClientTests(ClientFixture, unittest.TestCase):
    def test_normal_joined_exec_uses_server_selector_original_command_and_receipt(self):
        result = self.invoke()
        record = self.lookup.return_value
        self.observe.assert_called_once_with("box", target=None, name="named", environment=None,
                                             registration=record)
        self.capabilities.assert_called_once()
        kwargs = self.submit.call_args.kwargs
        self.assertIs(kwargs["installed"], self.installed)
        self.assertIs(kwargs["registration"], record)
        self.assertIs(self.read.call_args.kwargs["registration"], record)
        self.assertEqual(self.read.call_args.kwargs["wait_seconds"], client.RESULT_WAIT_SECONDS)
        self.assertEqual(kwargs["argv"], ["printf", "--", "hello"])
        self.assertEqual(kwargs["request_id"], "original-exec")
        self.assertEqual(kwargs["output_mode"], "artifact")
        self.assertEqual(result["stdout"], "hello\n")
        self.assertEqual(result["job_id"], "a" * 32)
        self.assertEqual(result["request_id"], "original-exec")
        self.read.assert_called_once()
        self.legacy_submit.assert_not_called()

    def test_original_pipe_is_handed_once_to_the_supported_input_port(self):
        read_fd, write_fd = os.pipe()
        try:
            os.write(write_fd, b"synthetic original input\x00\xff")
            os.close(write_fd)
            write_fd = None
            captured = []
            def submit(*args, **kwargs):
                captured.append(os.read(kwargs["stdin_fd"], 1024))
                return self.receipt
            self.submit.side_effect = submit
            with patch("sandbox.hosting.host_exec.stdin_source", return_value=read_fd):
                self.invoke()
            self.assertEqual(captured, [b"synthetic original input\x00\xff"])
            self.assertEqual(os.read(read_fd, 1), b"")
            self.submit.assert_called_once()
        finally:
            os.close(read_fd)
            if write_fd is not None:
                os.close(write_fd)

    def test_tty_or_missing_stdin_is_a_real_empty_descriptor(self):
        inputs = []
        def submit(*args, **kwargs):
            inputs.append(os.read(kwargs["stdin_fd"], 1))
            return self.receipt
        self.submit.side_effect = submit
        self.invoke()
        self.assertEqual(inputs, [b""])

    def test_running_result_is_not_published_and_only_original_receipt_is_observed(self):
        self.read.side_effect = [{"status": "running", "result": None},
            {"status": "succeeded", "result": self.outcome}]
        self.invoke()
        self.assertEqual(self.read.call_count, 2)
        for call in self.read.call_args_list:
            self.assertEqual(call.args, ("box", self.receipt))
            # Each result read has its own finite budget, separate from the
            # original effect deadline (docs/remote-transport-status.md).
            self.assertEqual(call.kwargs["budget_seconds"], 60)
        self.submit.assert_called_once()

    def test_plain_capture_and_underlying_nonzero_exit_are_preserved(self):
        self.args.json = False
        self.outcome.update(ok=False, code="host_exec_failed", exit_code=7, stderr_bytes=b"notice\n")
        stdout_bytes, stderr_bytes = io.BytesIO(), io.BytesIO()
        stdout = io.TextIOWrapper(stdout_bytes, encoding="utf-8")
        stderr = io.TextIOWrapper(stderr_bytes, encoding="utf-8")
        with redirect_stdout(stdout), redirect_stderr(stderr), self.assertRaises(SystemExit) as failure:
            dispatch.dispatch_host_if_selected(self.args)
        self.assertEqual(failure.exception.code, 7)
        self.assertEqual(stdout_bytes.getvalue(), b"hello\n")
        self.assertEqual(stderr_bytes.getvalue(), b"notice\n")
        self.submit.assert_called_once()

    def test_verified_artifact_bytes_are_written_exactly_to_plain_output(self):
        self.args.json = False
        content = b"\x00\xff\xfe" + b"AIza" + b"A" * 40
        self.outcome.update(stdout_bytes=content, stderr_bytes=b"\x80\x00", output_encoding="artifact-bytes", exit_code=7,
                            ok=False, code="host_exec_failed")
        stdout_bytes, stderr_bytes = io.BytesIO(), io.BytesIO()
        stdout = io.TextIOWrapper(stdout_bytes, encoding="utf-8")
        stderr = io.TextIOWrapper(stderr_bytes, encoding="utf-8")
        with redirect_stdout(stdout), redirect_stderr(stderr), self.assertRaises(SystemExit) as failure:
            dispatch.dispatch_host_if_selected(self.args)
        self.assertEqual(failure.exception.code, 7)
        self.assertEqual(stdout_bytes.getvalue(), content)
        self.assertEqual(stderr_bytes.getvalue(), b"\x80\x00")
        self.submit.assert_called_once()

    def test_user_json_default_keeps_utf8_projection_of_verified_artifact_bytes(self):
        self.outcome.update(stdout_bytes=b"\x00\xff", stderr_bytes=b"\x80", output_encoding="artifact-bytes")
        result = self.invoke()
        self.assertEqual(result["stdout"], "\x00\ufffd")
        self.assertEqual(result["stderr"], "\ufffd")
        self.assertNotIn("stdout_bytes", result)
        self.assertEqual(result["job_id"], "a" * 32)

    def test_text_output_cut_at_the_capture_limit_says_so_and_exits_non_zero(self):
        # Feedback 49285d31: stdout stopped at 1 MiB while sb exited 0.
        from sandbox.hosting import host_exec
        self.args.json = False
        self.outcome.update(stdout_bytes=b"x" * 16, stdout_truncated=True)
        stdout, stderr = io.TextIOWrapper(io.BytesIO()), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr), self.assertRaises(SystemExit) as caught:
            dispatch.dispatch_host_if_selected(self.args)
        self.assertEqual(caught.exception.code, host_exec.EXIT_OUTPUT_TRUNCATED)
        self.assertIn("host_exec_output_truncated: stdout stopped at 1 MiB", stderr.getvalue())

    def test_text_output_cut_keeps_the_commands_own_failure_status(self):
        self.args.json = False
        self.outcome.update(ok=False, code="host_exec_failed", exit_code=7,
                            stderr_bytes=b"e", stderr_truncated=True)
        raw = io.BytesIO()
        stdout, stderr = io.TextIOWrapper(io.BytesIO()), io.TextIOWrapper(raw, write_through=True)
        with redirect_stdout(stdout), redirect_stderr(stderr), self.assertRaises(SystemExit) as caught:
            dispatch.dispatch_host_if_selected(self.args)
        self.assertEqual(caught.exception.code, 7)
        stderr.flush()
        self.assertIn(b"stderr stopped at 1 MiB", raw.getvalue())

    def test_json_output_reports_truncation_in_its_flags(self):
        self.outcome.update(stdout_truncated=True)
        self.assertTrue(self.invoke()["stdout_truncated"])

    def test_missing_byte_stream_refuses_with_original_handle(self):
        self.outcome.update(stdout_bytes=b"synthetic", output_encoding="artifact-bytes")
        self.outcome.pop("stderr_bytes")
        output = io.StringIO()
        with redirect_stdout(output), self.assertRaises(SystemExit):
            dispatch.dispatch_host_if_selected(self.args)
        result = json.loads(output.getvalue())
        self.assertEqual(result["code"], "server_cli_exec_observation_unavailable")
        self.assertEqual(result["job_id"], "a" * 32)

    def test_byte_fields_without_the_verified_artifact_contract_are_not_rendered(self):
        self.outcome.update(stdout_bytes=b"synthetic", stderr_bytes=b"")
        self.outcome.pop("output_encoding")
        output = io.StringIO()
        with redirect_stdout(output), self.assertRaises(SystemExit):
            dispatch.dispatch_host_if_selected(self.args)
        self.assertEqual(json.loads(output.getvalue())["code"], "server_cli_exec_observation_unavailable")
        self.assertNotIn("synthetic", output.getvalue())

    def test_artifact_request_does_not_downgrade_to_utf8_log_output(self):
        for key in ("stdout_bytes", "stderr_bytes", "output_encoding"):
            self.outcome.pop(key)
        self.outcome.update(stdout="unverified UTF8 fallback", stderr="")
        output = io.StringIO()
        with redirect_stdout(output), self.assertRaises(SystemExit):
            dispatch.dispatch_host_if_selected(self.args)
        result = json.loads(output.getvalue())
        self.assertEqual(result["code"], "server_cli_exec_observation_unavailable")
        self.assertEqual(result["job_id"], "a" * 32)
        self.assertNotIn("unverified UTF8", output.getvalue())

    def test_retained_pre_effect_refusal_requires_no_byte_artifacts(self):
        self.read.return_value = {"status": "failed", "result": {"ok": False,
            "code": "anonymous_stdin_capacity_unavailable", "exit_code": 1,
            "error": "no job effect was dispatched because the server slot was occupied"}}
        output = io.StringIO()
        with redirect_stdout(output), self.assertRaises(SystemExit) as failure:
            dispatch.dispatch_host_if_selected(self.args)
        self.assertEqual(failure.exception.code, 1)
        self.assertEqual(json.loads(output.getvalue())["code"], "anonymous_stdin_capacity_unavailable")
        self.submit.assert_called_once()

    def test_lost_acceptance_preserves_request_and_never_observes_or_replays(self):
        self.submit.side_effect = execute.ServerCLIExecAcceptanceUnknown("original-exec")
        output = io.StringIO()
        with redirect_stdout(output), self.assertRaises(SystemExit):
            dispatch.dispatch_host_if_selected(self.args)
        result = json.loads(output.getvalue())
        self.assertEqual(result["acceptance"], "unknown")
        self.assertEqual(result["request_id"], "original-exec")
        self.assertNotIn("job_id", result)
        self.submit.assert_called_once()
        self.read.assert_not_called()

    def lost_receipt(self, rows, *, provenance=None, interrupt=None):
        """Submit loses its receipt; a fake transport answers the ledger lookup."""
        deadline = (datetime.now(timezone.utc) + timedelta(seconds=30)).isoformat()
        proof = {"server_cli.remote_name": "box", "server_cli.target_selector_digest": "sha256:" + "d" * 64,
                 "server_cli.stdin_sha256": "e" * 64, "server_cli.absolute_deadline_at": deadline}
        source = {"commit": "c" * 40, "identity": "sha256:" + "b" * 64}
        self.submit.side_effect = execute.ServerCLIExecAcceptanceUnknown("original-exec", expected={
            "remote_name": "box", "selector_digest": proof["server_cli.target_selector_digest"],
            "provenance": proof, "source": source})
        self.controls = []
        def control(_transport, remote_name, argv, *, timeout=25):
            self.controls.append(list(argv))
            if interrupt is not None:
                raise interrupt
            if argv[0] == "job-list":
                return {"ok": True, "jobs": rows}
            if argv[0] == "job-status":
                return {"ok": True, "job_id": argv[1], "request_id": "original-exec", "kind": "server-cli",
                        "target_kind": "local", "source_commit": source["commit"], "source_identity": source["identity"],
                        "execution_policy_provenance_json": json.dumps(provenance or proof)}
            raise AssertionError("lookup is read-only: " + argv[0])
        from sandbox.transports.remote_jobs import RemoteJobTransport
        self.enterContext(patch.object(RemoteJobTransport, "control", new=control))

    MATCH = {"job_id": "f" * 32, "request_id": "original-exec", "kind": "server-cli",
             "source_commit": "c" * 40, "source_identity": "sha256:" + "b" * 64}

    def test_lost_receipt_with_one_ledger_match_reports_the_original_job_result(self):
        self.lost_receipt([self.MATCH])
        result = self.invoke()
        self.assertEqual(result["job_id"], "f" * 32)
        self.assertEqual(result["request_id"], "original-exec")
        self.assertEqual(result["stdout"], "hello\n")
        self.assertEqual([argv[0] for argv in self.controls], ["job-list", "job-status"])
        self.submit.assert_called_once()
        recovered = self.read.call_args.args[1]
        self.assertEqual(recovered["job_id"], "f" * 32)
        self.legacy_submit.assert_not_called()

    def test_lost_receipt_match_whose_result_is_unreadable_is_accepted_with_an_inspect_hint(self):
        self.lost_receipt([self.MATCH])
        self.read.side_effect = execute.ServerCLIExecObservationUnavailable({"job_id": "f" * 32})
        # Failed polls continue until the original deadline; jump past it.
        clock = itertools.count(0, 100)
        self.enterContext(patch.object(client, "time", SimpleNamespace(
            monotonic=lambda: next(clock), sleep=lambda _seconds: None)))
        result, code = self.run_failure()
        self.assertEqual(code, 1)
        self.assertEqual(result["acceptance"], "accepted")
        self.assertEqual(result["code"], "server_cli_exec_observation_unavailable")
        self.assertEqual(result["job_id"], "f" * 32)
        self.assertIn("sb job-status", result["hint"])
        self.submit.assert_called_once()

    def test_lost_receipt_without_one_exact_ledger_match_stays_unknown(self):
        match = self.MATCH
        cases = {"none": [], "two": [match, {**match, "job_id": "e" * 32}],
                 "prefix": [{**match, "request_id": "original-exec-2"}],
                 "other kind": [{**match, "kind": "test"}]}
        for name, rows in cases.items():
            with self.subTest(name=name):
                self.lost_receipt(rows)
                result, code = self.run_failure()
                self.assertEqual((result["acceptance"], code), ("unknown", 1))
                self.assertEqual(result["code"], "server_cli_exec_acceptance_unknown")
                self.assertNotIn("job_id", result)
                self.assertNotIn("job-start", [argv[0] for argv in self.controls])
        self.read.assert_not_called()
        self.assertEqual(self.submit.call_count, len(cases))

    def test_lost_receipt_match_with_a_different_request_digest_stays_unknown(self):
        self.lost_receipt([self.MATCH], provenance={"server_cli.remote_name": "box",
            "server_cli.target_selector_digest": "sha256:" + "d" * 64, "server_cli.stdin_sha256": "0" * 64,
            "server_cli.absolute_deadline_at": "2026-11-13T12:19:23+00:00"})
        result, _code = self.run_failure()
        self.assertEqual(result["acceptance"], "unknown")
        self.assertNotIn("job_id", result)
        self.read.assert_not_called()

    def test_lost_receipt_lookup_timeout_stays_unknown(self):
        import subprocess
        self.lost_receipt([], interrupt=subprocess.TimeoutExpired("ssh", 15))
        result, code = self.run_failure()
        self.assertEqual((result["acceptance"], code), ("unknown", 1))
        self.assertEqual(self.controls, [["job-list", "--limit", "50", "--kind", "server-cli"]])
        self.read.assert_not_called()
        self.submit.assert_called_once()

    def test_interrupt_during_lookup_stays_unknown_with_interrupt_status(self):
        self.lost_receipt([], interrupt=KeyboardInterrupt())
        result, code = self.run_failure()
        self.assertEqual((result["acceptance"], code), ("unknown", 130))
        self.read.assert_not_called()

    def test_interrupt_during_submit_is_not_looked_up(self):
        self.lost_receipt([])
        self.submit.side_effect = KeyboardInterrupt()
        result, code = self.run_failure()
        self.assertEqual((result["acceptance"], code), ("unknown", 130))
        self.assertEqual(self.controls, [])
        self.read.assert_not_called()

    def test_one_failed_poll_of_a_running_job_keeps_polling_until_its_result(self):
        # Fable 1118 [5]: one failed poll (an SSH reconnect) used to end the command.
        self.read.side_effect = [{"status": "running", "result": None},
            execute.ServerCLIExecObservationUnavailable(self.receipt),
            {"status": "succeeded", "result": self.outcome}]
        result = self.invoke()
        self.assertEqual(result["stdout"], "hello\n")
        self.assertEqual(self.read.call_count, 3)
        self.submit.assert_called_once()

    def test_observation_failure_preserves_known_job_and_does_not_become_acceptance_unknown(self):
        # Past the original deadline one failed observation is the answer.
        self.receipt["execution_policy"]["provenance"]["server_cli.absolute_deadline_at"] = (
            datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        self.read.side_effect = execute.ServerCLIExecObservationUnavailable(self.receipt)
        output = io.StringIO()
        with redirect_stdout(output), self.assertRaises(SystemExit):
            dispatch.dispatch_host_if_selected(self.args)
        result = json.loads(output.getvalue())
        self.assertEqual(result["acceptance"], "accepted")
        self.assertEqual(result["job_id"], "a" * 32)
        self.assertEqual(result["code"], "server_cli_exec_observation_unavailable")
        self.submit.assert_called_once()
        self.read.assert_called_once()

    def test_preacceptance_capability_failure_is_closed_and_never_reads_output(self):
        self.submit.side_effect = sdk.ServerCLIUnavailable("untrusted raw provider response")
        output = io.StringIO()
        with redirect_stdout(output), self.assertRaises(SystemExit):
            dispatch.dispatch_host_if_selected(self.args)
        self.assertEqual(json.loads(output.getvalue())["acceptance"], "not_accepted")
        self.assertNotIn("untrusted raw", output.getvalue())
        self.read.assert_not_called()

    def test_server_selector_refusal_is_shown_with_its_code_and_hint(self):
        from sandbox.application.server_cli_targets import ServerTargetRefused
        self.args.name, self.args.target = None, "project/dev"
        for code, hint in (("host_server_target_evidence_unavailable", "an unclassified target needs sb host classify"),
                           ("host_target_busy", "being applied or reaped"),
                           ("host_target_invalid", "--target"),
                           ("host_target_unverified", "derived_environment APP_SOURCE_REVISION")):
            with self.subTest(code=code):
                self.observe.side_effect = ServerTargetRefused(code)
                output = io.StringIO()
                with redirect_stdout(output), self.assertRaises(SystemExit) as caught:
                    dispatch.dispatch_host_if_selected(self.args)
                self.assertEqual(caught.exception.code, 1)
                payload = json.loads(output.getvalue())
                self.assertEqual(payload["code"], code)
                self.assertEqual(payload["acceptance"], "not_accepted")
                self.assertIn(hint, payload["hint"])
                self.assertIn("no controller fallback", payload["error"])
                self.assertNotIn("job_id", payload)
        self.submit.assert_not_called()
        self.read.assert_not_called()
        self.legacy_submit.assert_not_called()

    def test_server_selector_refusal_plain_output_names_code_and_hint(self):
        from sandbox.application.server_cli_targets import ServerTargetRefused
        self.args.json = False
        self.args.name, self.args.target = None, "project/dev"
        self.observe.side_effect = ServerTargetRefused("host_server_target_evidence_unavailable")
        errors = io.StringIO()
        with redirect_stderr(errors), self.assertRaises(SystemExit):
            dispatch.dispatch_host_if_selected(self.args)
        self.assertIn("host_server_target_evidence_unavailable:", errors.getvalue())
        self.assertIn("hint: an unclassified target needs sb host classify", errors.getvalue())
        self.assertNotIn("--lifetime hosted --confirm", errors.getvalue())
        self.submit.assert_not_called()

    def test_stack_selector_evidence_refusal_never_asks_for_classify(self):
        from sandbox.application.server_cli_targets import ServerTargetRefused
        self.observe.side_effect = ServerTargetRefused("host_server_target_evidence_unavailable")
        for as_json in (True, False):
            with self.subTest(json=as_json):
                self.args.json = as_json
                output, errors = io.StringIO(), io.StringIO()
                with redirect_stdout(output), redirect_stderr(errors), self.assertRaises(SystemExit):
                    dispatch.dispatch_host_if_selected(self.args)
                hint = json.loads(output.getvalue())["hint"] if as_json else errors.getvalue()
                self.assertIn("sb host stack up", hint)
                self.assertIn("sb host stack list --remote box", hint)
                self.assertNotIn("classify", hint)
        self.submit.assert_not_called()

    def test_other_observation_failures_stay_unavailable_and_name_their_cause(self):
        self.observe.side_effect = sdk.ServerCLIUnavailable("host_target_busy")
        output = io.StringIO()
        with redirect_stdout(output), self.assertRaises(SystemExit):
            dispatch.dispatch_host_if_selected(self.args)
        payload = json.loads(output.getvalue())
        self.assertEqual(payload["code"], "server_cli_exec_unavailable")
        self.assertEqual(payload["cause"], "evidence_unavailable")
        self.assertIn("sb remote service status box", payload["hint"])
        self.assertNotIn("host_target_busy", output.getvalue())
        self.submit.assert_not_called()

    def test_missing_service_or_ambiguous_target_refuses_before_metadata_or_submission(self):
        for change in ({"service": None}, {"target": "other/dev"}, {"exec_argv": []},
                       {"tailnet_hostname": "unexpected"}, {"image_action": "up"}):
            with self.subTest(change=change), patch.dict(self.args.__dict__, change), \
                    redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as failure:
                dispatch.dispatch_host_if_selected(self.args)
            self.assertEqual(failure.exception.code, 2)
        self.observe.assert_not_called()
        self.submit.assert_not_called()

    def test_receiver_uses_actual_handler_before_controller_setup_and_never_redispatches(self):
        self.context.return_value = SimpleNamespace(origin_remote_name="box", request_id="original-exec", job_id="a" * 32)
        with patch("sandbox.commands.host_exec.cmd_host_exec") as handler:
            self.assertTrue(dispatch.dispatch_host_if_selected(self.args))
        handler.assert_called_once_with(self.args)
        self.lookup.assert_not_called()
        self.observe.assert_not_called()
        self.submit.assert_not_called()

    def test_revoked_selected_receiver_never_falls_back(self):
        self.context.side_effect = sdk.ServerCLIUnavailable("revoked selected job")
        with redirect_stdout(io.StringIO()), self.assertRaises(SystemExit):
            dispatch.dispatch_host_if_selected(self.args)
        self.lookup.assert_not_called()
        self.submit.assert_not_called()

    def test_other_alias_nonjoined_and_explicit_personal_keep_legacy_path(self):
        self.context.return_value = SimpleNamespace(origin_remote_name="another-alias")
        self.assertFalse(dispatch.dispatch_host_if_selected(self.args))
        self.context.return_value = None
        self.lookup.return_value = {"provisioned": True}
        self.assertFalse(dispatch.dispatch_host_if_selected(self.args))
        self.args.credential_scope = "personal-local"
        self.assertFalse(dispatch.dispatch_host_if_selected(self.args))
        self.observe.assert_not_called()
        self.submit.assert_not_called()

    def test_interrupt_during_wait_keeps_known_job_without_cancel_or_resubmit(self):
        self.read.side_effect = KeyboardInterrupt()
        output = io.StringIO()
        with redirect_stdout(output), self.assertRaises(SystemExit) as failure:
            dispatch.dispatch_host_if_selected(self.args)
        result = json.loads(output.getvalue())
        self.assertEqual(failure.exception.code, 130)
        self.assertEqual(result["job_id"], "a" * 32)
        self.assertEqual(result["acceptance"], "accepted")
        self.submit.assert_called_once()

    def test_wait_deadline_keeps_original_job_and_does_not_cancel_or_resubmit(self):
        self.receipt["execution_policy"]["provenance"]["server_cli.absolute_deadline_at"] = (
            datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        self.read.return_value = {"status": "running", "result": None}
        output = io.StringIO()
        with redirect_stdout(output), self.assertRaises(SystemExit):
            dispatch.dispatch_host_if_selected(self.args)
        self.assertEqual(json.loads(output.getvalue())["job_id"], "a" * 32)
        self.submit.assert_called_once()
        self.read.assert_called_once()
        self.sleep.assert_not_called()


class NamedCauseTests(ClientFixture, unittest.TestCase):
    """Every refusal names its step and cause; every lost result says how to read it."""

    def failed(self, error, step):
        error.exec_step = step
        return error

    def test_each_read_only_step_reports_its_name_and_cause(self):
        import subprocess
        from sandbox.application.server_cli_exec_cause import tagged
        from sandbox.resources.host_memory.remote import RemoteProtocolError
        from sandbox.transports.remote_jobs import RemoteJobTransportError
        cases = ((RemoteProtocolError("remote_unreachable", "private host detail"), "identity", "remote_unreachable"),
                 (subprocess.TimeoutExpired("ssh private", 9), "identity", "remote_ssh_timeout"),
                 (RemoteJobTransportError("private host detail"), "target", "remote_job_transport_error"),
                 (tagged(sdk.ServerCLIUnavailable("private"), "registration_changed"), "identity",
                  "registration_changed"),
                 (AssertionError("private host detail"), "target", "unexpected"))
        for error, step, cause in cases:
            with self.subTest(cause=cause):
                self.observe.side_effect = self.failed(error, step)
                result, code = self.run_failure()
                self.assertEqual((result["code"], result["acceptance"], code),
                                 ("server_cli_exec_unavailable", "not_accepted", 1))
                self.assertEqual((result["step"], result["cause"]), (step, cause))
                self.assertTrue(result["hint"])
                self.assertNotIn("private", json.dumps(result))
        self.assertEqual(result["error_type"], "AssertionError")
        self.submit.assert_not_called()

    def test_one_transient_failure_before_submission_is_read_again(self):
        self.observe.side_effect = [sdk.ServerCLIUnavailable("dropped"), {"synthetic": True}]
        self.assertEqual(self.invoke()["stdout"], "hello\n")
        self.assertEqual((self.observe.call_count, self.capabilities.call_count), (2, 2))
        self.submit.assert_called_once()

    def test_a_second_or_a_lasting_failure_is_not_read_again(self):
        from sandbox.application.server_cli_exec_cause import tagged
        from sandbox.application.server_cli_targets import ServerTargetRefused
        for error, reads in ((sdk.ServerCLIUnavailable("dropped"), 2),
                             (tagged(sdk.ServerCLIUnavailable(""), "tailnet_ssh_denied"), 1),
                             (ServerTargetRefused("host_target_busy"), 1)):
            with self.subTest(error=error):
                self.observe.reset_mock()
                self.observe.side_effect = error
                self.run_failure()
                self.assertEqual(self.observe.call_count, reads)

    def test_a_failure_after_the_submission_is_never_submitted_again(self):
        self.enterContext(patch.object(execute, "recover_server_cli_exec_acceptance",
            side_effect=lambda _remote, unknown: setattr(unknown, "lookup", "no_match")))
        self.submit.side_effect = execute.ServerCLIExecAcceptanceUnknown("original-exec", cause="connection_lost")
        result, _code = self.run_failure()
        self.assertEqual((result["acceptance"], result["cause"]), ("unknown", "connection_lost"))
        self.assertIn("may have run", result["error"])
        self.assertIn("do not include this request", result["error"])
        self.assertIn("request_id original-exec in sb job-list --remote box", result["hint"])
        self.submit.assert_called_once()

    def test_an_error_that_proves_nothing_was_sent_is_a_refusal(self):
        for error, code, status in ((OSError("private"), "server_cli_exec_unavailable", 1),
                                    (KeyboardInterrupt(), "host_exec_interrupted", 130)):
            with self.subTest(error=type(error).__name__):
                error.nothing_sent = True
                self.submit.side_effect = error
                result, exit_code = self.run_failure()
                self.assertEqual((result["code"], result["acceptance"], exit_code), (code, "not_accepted", status))

    def test_a_usage_refusal_says_what_is_missing(self):
        for change, expected in (({"service": None}, "--service"), ({"exec_argv": []}, "after --"),
                                 ({"target": "other/dev"}, "cannot be combined"), ({"name": None}, "--name STACK"),
                                 ({"timeout": 9999}, "--timeout must be between")):
            with self.subTest(change=change), patch.dict(self.args.__dict__, change):
                result, code = self.run_failure()
                self.assertEqual((result["code"], code), ("host_exec_usage", 2))
                self.assertIn(expected, result["error"])

    def test_an_unknown_service_lists_the_running_ones(self):
        refused = execute.ServerCLIExecRefused("host_exec_unknown_service", "")
        refused.running_services = ["db", "wordpress"]
        self.submit.side_effect = refused
        result, _code = self.run_failure()
        self.assertEqual(result["services"], ["db", "wordpress"])
        self.assertIn("Running services: db, wordpress.", result["error"])

    def test_credential_options_name_themselves(self):
        self.args.credential_scope = "personal-local"
        self.assertEqual(self.run_failure()[0]["cause"], "credentials_unsupported")

    def test_a_lost_result_names_its_cause_and_the_commands_that_read_it(self):
        from sandbox.application.server_cli_capture import artifact_id
        self.read.side_effect = execute.ServerCLIExecObservationUnavailable(self.receipt, step="capture",
            cause="capture_unusable", lifecycle="succeeded")
        result, code = self.run_failure()
        self.assertEqual((result["code"], code), ("server_cli_exec_observation_unavailable", 1))
        self.assertEqual((result["step"], result["cause"], result["job_lifecycle"]),
                         ("capture", "capture_unusable", "succeeded"))
        self.assertIn(f"sb job-status {'a' * 32} --remote box", result["hint"])
        self.assertIn(f"sb job-artifact-get {'a' * 32} {artifact_id('a' * 32, 'stdout')} --remote box", result["hint"])
        # The job has ended, so waiting out --timeout would not change its output.
        self.assertEqual(self.read.call_count, client.UNUSABLE_READS)
        self.submit.assert_called_once()

    def test_a_transport_failure_after_the_job_ended_is_still_read_again(self):
        failed = execute.ServerCLIExecObservationUnavailable(self.receipt, step="output",
            cause="remote_unreachable", lifecycle="succeeded")
        self.read.side_effect = [failed] * 5 + [{"status": "succeeded", "result": self.outcome}]
        self.assertEqual(self.invoke()["stdout"], "hello\n")

    def test_a_closed_reader_is_told_apart_from_a_lost_result(self):
        class Closed(io.StringIO):
            def write(self, _text):
                raise BrokenPipeError()
        for status, expected in ((0, 1), (7, 7)):
            self.outcome.update(exit_code=status, ok=not status, code="host_exec_failed" if status else "ok")
            errors = io.StringIO()
            with self.subTest(status=status), redirect_stdout(Closed()), redirect_stderr(errors), \
                    self.assertRaises(SystemExit) as failure:
                dispatch.dispatch_host_if_selected(self.args)
            self.assertEqual(failure.exception.code, expected)
            result = json.loads(errors.getvalue())
            self.assertEqual(result["code"], "host_exec_output_write_failed")
            self.assertIn(f"finished with exit {status}", result["error"])
            self.assertIn("sb job-artifact-get", result["hint"])

    def test_empty_timed_out_exec_preserves_cli_exit_status(self):
        """The job ended at its deadline with empty stdout: a named cause, but still exit 1."""
        from sandbox.application.server_cli_exec_cause import with_stopped_result
        receipt = {"execution_policy": {"provenance": {"server_cli.remote_name": "box"}}}
        self.read.return_value = with_stopped_result(
            {"status": "timed_out", "job_id": "a" * 32, "receipt": receipt}, {"lifecycle": "timed_out"})
        result, status = self.run_failure()
        self.assertEqual((result["code"], result["exit_code"], status), ("host_exec_job_timed_out", 1, 1))

    def test_plain_output_names_the_code_and_job_of_a_stopped_command(self):
        self.args.json = False
        self.read.return_value = {"status": "timed_out", "result": {"ok": False, "exit_code": 1,
            "code": "host_exec_job_timed_out", "error": "stopped at its deadline", "hint": "read it"}}
        errors = io.StringIO()
        with redirect_stderr(errors), self.assertRaises(SystemExit) as failure:
            dispatch.dispatch_host_if_selected(self.args)
        self.assertEqual(failure.exception.code, 1)
        self.assertIn("host_exec_job_timed_out: stopped at its deadline", errors.getvalue())
        self.assertIn("job_id=" + "a" * 32, errors.getvalue())
        self.assertIn("hint: read it", errors.getvalue())


class ReboundAliasTests(unittest.TestCase):
    """The alias starts to name another machine while one command runs."""

    def run_command(self, rebound_at):
        from tests.test_server_cli import OWNER
        from tests.test_server_cli_target_observation import snapshot
        from sandbox.application import server_cli_targets as targets
        first = {"joined": True, "provisioned": True, "control_transport": "tailscale",
            "ssh": "deploy@203.0.113.20", "tailscale_host": "100.64.1.2",
            "control_identity": {"schema_version": 1, "target_identity": OWNER.target_identity},
            "mcp_service": {"ownership_marker": OWNER.ownership_marker, "runtime_revision": OWNER.runtime_revision}}
        seen, sent = set(), []

        def get_remote(_name, **_options):
            return {**first, "tailscale_host": "100.64.9.9"} if rebound_at in seen else first

        def control(_self, _name, argv, **_options):
            if "--inspect-host-target" in argv:
                return {"ok": True, **snapshot()}
            return {"ok": True, "target_identity": OWNER.target_identity,
                "ownership_marker": OWNER.ownership_marker, "runtime_revision": OWNER.runtime_revision,
                "server_exec_capabilities": [execute.CONTRACT],
                "server_exec_capture_capabilities": ["job.server-cli.capture-artifact.v1"]}

        def identity(*_args, **_options):
            seen.add("authenticated")
            return {"target_identity": OWNER.target_identity}
        observe = targets.observe_server_cli_target

        def observed(*args, **options):
            value = observe(*args, **options)
            seen.add("observed")
            return value

        def send(_self, argv, **options):
            sent.append((argv, os.read(options["stdin"], 64)))
            return SimpleNamespace(returncode=1, stdout='{"ok": false, "status": "refused"}', stderr="",
                termination_reason=None, stdout_truncated=False, stderr_truncated=False)
        args = Namespace(action="exec", remote="box", name="fixture", target=None, environment=None,
            service="wordpress", exec_argv=["cat"], timeout=30, json=True, request_id="original-exec")
        output, (read_fd, write_fd) = io.StringIO(), os.pipe()
        os.write(write_fd, b"private input")
        os.close(write_fd)
        self.addCleanup(os.close, read_fd)
        lookup = lambda _record: "/srv/sb"
        lookup.shell_word = lambda _record: "/srv/sb"
        with patch.object(sdk, "server_cli_context_if_selected", return_value=None), \
                patch("sandbox.core._remote.get_remote", side_effect=get_remote), \
                patch("sandbox.core._remote.remote_sb_path", lookup), \
                patch("sandbox.transports.remote_jobs.RemoteJobTransport.control", control), \
                patch("sandbox.resources.context.authenticated_target_identity", side_effect=identity), \
                patch.object(targets, "observe_server_cli_target", observed), \
                patch("sandbox.services.process.BoundedProcessRunner.run", send), \
                patch("sandbox.hosting.host_exec.stdin_source", return_value=read_fd), \
                redirect_stdout(output), self.assertRaises(SystemExit):
            client.dispatch_exec_if_selected(args)
        return json.loads(output.getvalue()), sent

    def test_stdin_never_reaches_a_machine_that_was_not_authenticated(self):
        for moment, code in (("authenticated", "server_cli_exec_unavailable"),
                             ("observed", "server_cli_exec_identity_changed")):
            with self.subTest(moment=moment):
                payload, sent = self.run_command(moment)
                self.assertEqual(sent, [])
                self.assertEqual((payload["code"], payload["acceptance"]), (code, "not_accepted"))

    def test_an_unchanged_alias_is_sent_the_input_once(self):
        payload, sent = self.run_command("never")
        self.assertEqual([item[1] for item in sent], [b"private input"])
        self.assertEqual(payload["code"], "server_cli_exec_refused")


if __name__ == "__main__":
    unittest.main()
