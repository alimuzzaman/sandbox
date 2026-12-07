"""Protocol 29: refusal ``reason``/``locator`` and busy detail on the wire.

Each test runs the real server handler, carries its printed JSON line through
the real controller parser, and checks what reaches the caller. No Docker,
Git, SSH or durable job is used.
"""
from contextlib import redirect_stdout
import io
import json
from types import SimpleNamespace
import unittest
from unittest import mock

from sandbox.application import server_cli_exec as execute
from sandbox.application import server_cli_targets as targets
from sandbox.commands import job_policy, jobs_runtime
from sandbox.hosting import host_exec
from sandbox.hosting import server_target_selection as selection
from sandbox.hosting.target_resolution import TargetRefusal
from sandbox.remote_runtime import shapes
from sandbox.transports import remote_jobs
from sandbox.workspaces import checkout
from tests import test_server_cli_no_source_exec as no_source
from tests import test_server_cli_target_observation as observation
from tests.test_server_exec_reason_contracts import render

DRIFT = "deploy/sandbox/compose.yml"
EVIDENCE = "host_server_target_evidence_unavailable"


def target_refusal(code=EVIDENCE, reason="compose_file_drift", locator=DRIFT):
    refusal = TargetRefusal(code, "server target evidence is missing, changed or uncertain")
    refusal.reason, refusal.locator = reason, locator
    return refusal


def job_start_refusal(error):
    """The JSON line the installed ``job-start`` prints for ``error``."""
    args = SimpleNamespace(server_cli_exec_selector="{}")
    output = io.StringIO()
    with mock.patch.object(execute, "receive_server_cli_exec", side_effect=error), \
            redirect_stdout(output), unittest.TestCase().assertRaises(SystemExit):
        jobs_runtime.cmd_job_start(None, args)
    return json.loads(output.getvalue())


def capabilities_refusal(error):
    """The JSON line the installed ``job-capabilities --inspect-host-target`` prints."""
    args = SimpleNamespace(inspect_host_target=True, origin_remote_name="box",
                           target=None, name="fixture", environment=None)
    output = io.StringIO()
    with mock.patch.object(targets, "inspect_current_server_target", side_effect=error), \
            redirect_stdout(output), unittest.TestCase().assertRaises(SystemExit):
        job_policy.cmd_job_capabilities(None, args)
    return json.loads(output.getvalue())


def submit(payload):
    """Run the controller's real submit path against one server receipt."""
    case = no_source.NoSourceClientTests("invoke")
    with unittest.TestCase().assertRaises(execute.ServerCLIExecRefused) as refused:
        case.invoke(payload=payload)
    return refused.exception


def observe(payload):
    """Run the controller's real target observation against one server refusal."""
    case = observation.TargetObservationTests("observe")
    with unittest.TestCase().assertRaises(targets.ServerTargetRefused) as refused:
        case.observe(payload, returncode=1)
    return refused.exception


class JobStartWireTests(unittest.TestCase):
    def test_server_names_reason_and_project_relative_locator(self):
        refused = execute.ServerCLIExecRefused(EVIDENCE, "fixed", reason="compose_file_drift", locator=DRIFT)
        receipt = job_start_refusal(refused)
        self.assertEqual(receipt, {"ok": False, "code": EVIDENCE, "status": "refused",
            "error": "fixed server exec could not be admitted; no job was accepted",
            "reason": "compose_file_drift", "locator": DRIFT})

    def test_server_target_refusal_from_the_receiver_carries_its_reason(self):
        # The receiver maps a selector refusal to its outer code; the wire keeps the cause.
        refused = targets.ServerTargetRefused("host_target_busy", reason="recovery_operation_active")
        receipt = job_start_refusal(refused)
        self.assertEqual((receipt["code"], receipt["reason"]), ("host_target_busy", "recovery_operation_active"))
        self.assertNotIn("locator", receipt)

    def test_refusal_without_a_reason_keeps_the_v28_shape(self):
        receipt = job_start_refusal(execute.ServerCLIExecRefused("host_exec_stdin_mismatch", "fixed"))
        self.assertEqual(set(receipt), {"ok", "code", "status", "error"})

    def test_v29_server_to_v29_controller_end_to_end(self):
        receipt = job_start_refusal(
            execute.ServerCLIExecRefused(EVIDENCE, "fixed", reason="compose_file_drift", locator=DRIFT))
        refused = submit(receipt)
        self.assertEqual((refused.code, refused.reason, refused.locator), (EVIDENCE, "compose_file_drift", DRIFT))
        self.assertEqual(execute.refusal_reason(refused), ("compose_file_drift", DRIFT))
        payload, _ = render(refused.code, reason=refused.reason, locator=refused.locator)
        self.assertEqual((payload["code"], payload["reason"], payload["locator"]),
                         (EVIDENCE, "compose_file_drift", DRIFT))
        self.assertIn("Compose file " + DRIFT, payload["hint"])

    def test_v28_server_refusal_reaches_v29_controller_without_reason(self):
        refused = submit({"ok": False, "code": EVIDENCE, "status": "refused",
                          "error": "fixed server exec could not be admitted; no job was accepted"})
        self.assertEqual((refused.code, refused.reason, refused.locator), (EVIDENCE, None, None))
        payload, _ = render(refused.code, reason=refused.reason, locator=refused.locator)
        self.assertNotIn("reason", payload)
        self.assertNotIn("locator", payload)

    def test_unknown_or_unsafe_values_degrade_to_none(self):
        base = {"ok": False, "code": EVIDENCE, "status": "refused", "error": "fixed"}
        for extra, expected in (
                ({"reason": "future_reason", "locator": DRIFT}, (None, None)),
                ({"reason": "/etc/passwd"}, (None, None)),
                ({"reason": 7, "locator": DRIFT}, (None, None)),
                ({"reason": "compose_file_drift", "locator": "/home/u/sandbox/deploy-src/compose.yml"},
                 ("compose_file_drift", None)),
                ({"reason": "compose_file_drift", "locator": "../compose.yml"}, ("compose_file_drift", None)),
                ({"reason": "summary_missing", "locator": DRIFT}, ("summary_missing", None))):
            with self.subTest(extra=extra):
                self.assertEqual(host_exec.named_refusal_reason({**base, **extra}, EVIDENCE), expected)
                refused = submit({**base, **extra})
                self.assertEqual((refused.reason, refused.locator), expected)

    def test_reason_is_ignored_outside_target_codes_and_non_refusals(self):
        receipt = {"ok": False, "code": "host_exec_stdin_mismatch", "status": "refused",
                   "reason": "compose_file_drift", "locator": DRIFT}
        self.assertEqual(host_exec.named_refusal_reason(receipt, "host_exec_stdin_mismatch"), (None, None))
        for other in ({**receipt, "code": EVIDENCE, "job_id": "a" * 32}, {**receipt, "code": EVIDENCE, "ok": True},
                      "not a receipt", None):
            self.assertEqual(host_exec.named_refusal_reason(other, EVIDENCE), (None, None))
        # A code the server names outside the closed set becomes the catch-all.
        self.assertEqual(host_exec.named_refusal_reason({**receipt, "code": "made_up"}, EVIDENCE), (None, None))

    def test_v28_style_parser_ignores_additive_keys(self):
        receipt = job_start_refusal(
            execute.ServerCLIExecRefused(EVIDENCE, "fixed", reason="compose_file_drift", locator=DRIFT))
        self.assertEqual(host_exec.named_refusal(receipt, execute.REFUSAL_CODES), EVIDENCE)
        legacy = {key: receipt[key] for key in ("ok", "code", "status", "error")}
        self.assertEqual(host_exec.named_refusal(legacy, execute.REFUSAL_CODES), EVIDENCE)


class CapabilitiesWireTests(unittest.TestCase):
    def test_server_names_reason_and_locator(self):
        payload = capabilities_refusal(target_refusal())
        self.assertEqual(payload, {"schema_version": 1, "ok": False, "code": EVIDENCE,
            "error": "owner target metadata is unavailable; no job was accepted",
            "reason": "compose_file_drift", "locator": DRIFT})

    def test_server_drops_unknown_reason_and_unsafe_locator(self):
        self.assertNotIn("reason", capabilities_refusal(target_refusal(reason="future_reason")))
        unsafe = capabilities_refusal(target_refusal(locator="/srv/sandbox/deploy-src/compose.yml"))
        self.assertEqual(unsafe["reason"], "compose_file_drift")
        self.assertNotIn("locator", unsafe)
        plain = capabilities_refusal(TargetRefusal(EVIDENCE, "missing"))
        self.assertEqual(set(plain), {"schema_version", "ok", "code", "error"})

    def test_v29_server_to_v29_controller_end_to_end(self):
        refused = observe(capabilities_refusal(target_refusal()))
        self.assertEqual((refused.code, refused.reason, refused.locator), (EVIDENCE, "compose_file_drift", DRIFT))
        self.assertEqual(execute.refusal_reason(refused), ("compose_file_drift", DRIFT))
        busy = observe(capabilities_refusal(target_refusal("host_target_busy", "recovery_operation_active", None)))
        self.assertEqual((busy.code, busy.reason, busy.locator), ("host_target_busy", "recovery_operation_active", None))

    def test_v28_server_refusal_and_malformed_values_degrade_to_none(self):
        base = {"schema_version": 1, "ok": False, "code": EVIDENCE, "error": "fixed"}
        for extra, expected in (({}, (None, None)),
                                ({"reason": "future_reason", "locator": DRIFT}, (None, None)),
                                ({"reason": "Compose File Drift"}, (None, None)),
                                ({"reason": "compose_file_drift", "locator": "../x.yml"}, ("compose_file_drift", None)),
                                ({"reason": "compose_file_drift", "locator": ["x"]}, ("compose_file_drift", None))):
            with self.subTest(extra=extra):
                refused = observe({**base, **extra})
                self.assertEqual((refused.code, refused.reason, refused.locator), (EVIDENCE,) + expected)

    def test_reason_is_not_kept_for_codes_outside_the_contract(self):
        refused = observe({"schema_version": 1, "ok": False, "code": "host_target_invalid",
                           "reason": "compose_file_drift", "locator": DRIFT})
        self.assertEqual((refused.code, refused.reason, refused.locator), ("host_target_invalid", None, None))

    def test_transport_carries_only_token_shaped_reason(self):
        def control(payload):
            transport = remote_jobs.RemoteJobTransport(deploy=None,
                ssh_run=lambda *a, **k: SimpleNamespace(returncode=1, stdout=json.dumps(payload), stderr=""),
                remote_lookup=lambda name: {"provisioned": True}, remote_sb_path=lambda remote: "sb")
            with self.assertRaises(remote_jobs.RemoteJobTransportError) as caught:
                transport.control("box", ["job-capabilities"])
            return caught.exception
        error = control({"ok": False, "code": EVIDENCE, "reason": "compose_file_drift", "locator": DRIFT})
        self.assertEqual((error.remote_code, error.remote_reason, error.remote_locator),
                         (EVIDENCE, "compose_file_drift", DRIFT))
        error = control({"ok": False, "code": EVIDENCE, "reason": "Not A Token", "locator": DRIFT})
        self.assertEqual((error.remote_reason, error.remote_locator), (None, None))
        error = control({"ok": False, "code": EVIDENCE, "locator": DRIFT})
        self.assertEqual((error.remote_reason, error.remote_locator), (None, None))


class BusyDetailShapeTests(unittest.TestCase):
    def test_busy_keys_are_recorded_on_both_sides_of_the_protocol(self):
        recorded = json.loads(shapes.MANIFEST.read_text())
        self.assertGreaterEqual(recorded["spoken"], 29)
        producer = set(recorded["shapes"]["sandbox/workspaces/checkout.py"])
        self.assertIn("busy_detail:detail={busy_cause}", producer)
        self.assertIn("busy_detail:detail[holder_job_id]=", producer)
        reader = set(recorded["shapes"]["sandbox/transports/remote_jobs.py"])
        for key in ("busy_cause", "holder_job_id"):
            self.assertIn(f"_materialization_failure:read[{key}]", reader)
            self.assertIn(f"_workspace_busy_error:read[{key}]", reader)

    def test_busy_detail_reaches_the_controller_end_to_end(self):
        cause = sorted(remote_jobs.BUSY_CAUSES)[0]
        detail = checkout.busy_detail(cause, holder_job_id="job_000123")
        self.assertEqual(detail, {"busy_cause": cause, "holder_job_id": "job_000123"})
        line = json.dumps({"ok": False, "code": "workspace_materialization_busy", "detail": detail})
        message, retryable, parsed = remote_jobs._materialization_failure(line)
        self.assertTrue(retryable)
        busy = remote_jobs._workspace_busy_error(message, parsed)
        self.assertEqual((busy.busy_cause, busy.holder_job_id), (cause, "job_000123"))
        self.assertIn("held by job job_000123", message)

    def test_busy_detail_without_holder_and_unknown_cause(self):
        cause = sorted(remote_jobs.BUSY_CAUSES)[0]
        self.assertEqual(checkout.busy_detail(cause), {"busy_cause": cause})
        line = json.dumps({"ok": False, "code": "workspace_materialization_busy",
                           "detail": {"busy_cause": "future_cause", "holder_job_id": "../x"}})
        message, _, parsed = remote_jobs._materialization_failure(line)
        busy = remote_jobs._workspace_busy_error(message, parsed)
        self.assertEqual((busy.busy_cause, busy.holder_job_id), (None, None))


if __name__ == "__main__":
    unittest.main()
