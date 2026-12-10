"""Bounded ``reason`` beside the stable outer refusal code (plan task 2.2).

The real selector runs against the synthetic owner fixture of
tests/test_host_server_owner.py; no Docker, Git, SSH or durable job is used.
"""
from argparse import Namespace
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import unittest

from sandbox.application import server_cli_exec as execute
from sandbox.application.server_cli_targets import ServerTargetRefused
from sandbox.hosting import host_exec
from sandbox.hosting import server_cli_exec_client as client
from sandbox.hosting import server_target_selection as selection
from sandbox.hosting.target_resolution import TargetRefusal
from tests import test_host_server_owner as owner_tests

DRIFT = "deploy/sandbox/compose.yml"
OUTER = ("host_server_target_evidence_unavailable", "server_cli_exec_target_unavailable")


def render(code, *, reason=None, locator=None, name=None, as_json=True):
    args = Namespace(json=as_json, name=name, target=None if name else "project/dev")
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        with unittest.TestCase().assertRaises(SystemExit):
            client._fail(args, code, "req-1", acceptance="not_accepted", reason=reason, locator=locator)
    return (json.loads(out.getvalue()) if as_json else None), err.getvalue()


class ClosedReasonTests(unittest.TestCase):
    def test_locator_is_strictly_project_relative(self):
        self.assertEqual(selection.safe_locator(DRIFT), DRIFT)
        for unsafe in ("/home/u/sandbox/deploy-src/hosts/p/compose.yml", "../compose.yml", "a/../b.yml",
                       "./compose.yml", "a//b.yml", "a\\b.yml", "compose.yml\n", "a\x00b", "", "x" * 256,
                       "c:/compose.yml", "a/b.yml/", None, 3):
            self.assertIsNone(selection.safe_locator(unsafe), repr(unsafe))

    def test_unknown_reason_and_locator_on_other_reasons_are_dropped(self):
        self.assertEqual(selection.target_reason("not_a_reason", DRIFT), (None, None))
        self.assertEqual(selection.target_reason("summary_missing", DRIFT), ("summary_missing", None))
        self.assertEqual(selection.target_reason("compose_file_drift", "/abs/x.yml"),
                         ("compose_file_drift", None))
        with self.assertRaises(TargetRefusal) as refused:
            selection._refuse(reason="made_up", locator=DRIFT)
        self.assertEqual((refused.exception.code, refused.exception.reason, refused.exception.locator),
                         (selection.UNAVAILABLE, "evidence_invalid", None))

    def test_every_reason_is_raised_by_some_refusal_branch(self):
        import inspect
        source = inspect.getsource(selection)
        branches = source.split("def _refuse(")[1]
        unused = {reason for reason in selection.REASONS - {"evidence_invalid"}
                  if f'reason="{reason}"' not in branches and f'"{reason}" if' not in branches
                  and f'else "{reason}"' not in branches}
        self.assertEqual(unused, set(selection.RETIRED_REASONS))
        self.assertLessEqual(selection.RETIRED_REASONS, selection.REASONS)


class ClientHintTests(unittest.TestCase):
    def test_every_reason_renders_a_distinct_safe_hint_under_the_unchanged_code(self):
        seen = {}
        for code in OUTER:
            for reason in sorted(selection.REASONS):
                locator = DRIFT if reason in selection.LOCATOR_REASONS else None
                payload, _ = render(code, reason=reason, locator=locator)
                self.assertEqual(payload["code"], code)
                self.assertEqual(payload["reason"], reason)
                self.assertEqual(payload.get("locator"), locator)
                hint = payload["hint"]
                for leak in ("/home", "/root", "/Users", "deploy-src", "sandbox-host-", "services:"):
                    self.assertNotIn(leak, hint)
                if locator:
                    self.assertIn(DRIFT, hint)
                seen.setdefault(code, {})[reason] = hint
        for code in OUTER:
            self.assertEqual(len(set(seen[code].values())), len(selection.REASONS), code)
        generic, _ = render(OUTER[0])
        self.assertNotIn(generic["hint"], set(seen[OUTER[0]].values()))

    def test_drift_names_the_file_not_a_missing_lifetime_record(self):
        payload, _ = render(OUTER[0], reason="compose_file_drift", locator=DRIFT, name="named")
        self.assertIn("Compose file deploy/sandbox/compose.yml", payload["hint"])
        self.assertNotIn("lifetime", payload["hint"])
        self.assertNotIn("stack up", payload["hint"])

    def test_missing_lifetime_record_keeps_the_stack_and_target_split(self):
        stack, _ = render(OUTER[0], reason="lifetime_record_missing", name="named")
        plain, _ = render(OUTER[0], reason="lifetime_record_missing")
        self.assertIn("sb host stack list", stack["hint"])
        self.assertIn("stack up", stack["hint"])
        self.assertIn("sb host classify", plain["hint"])

    def test_unsafe_locator_is_never_rendered(self):
        payload, _ = render(OUTER[0], reason="compose_file_drift", locator="/srv/sandbox/deploy-src/x.yml")
        self.assertNotIn("locator", payload)
        self.assertNotIn("/srv", payload["hint"])
        self.assertIn("A Compose file", payload["hint"])

    def test_reason_is_ignored_for_codes_outside_the_target_contract(self):
        payload, _ = render("host_exec_argv_unsafe", reason="compose_file_drift", locator=DRIFT)
        self.assertNotIn("reason", payload)
        self.assertNotIn("locator", payload)
        self.assertEqual(payload["hint"], "pass secret values on stdin, never in the command line")

    def test_text_mode_prints_reason_and_locator(self):
        _, err = render(OUTER[0], reason="compose_file_drift", locator=DRIFT, as_json=False)
        self.assertIn("host_server_target_evidence_unavailable:", err)
        self.assertIn("reason: compose_file_drift (deploy/sandbox/compose.yml)", err)
        self.assertIn("hint: Compose file deploy/sandbox/compose.yml", err)


class CompatibilityTests(unittest.TestCase):
    def test_new_client_renders_an_old_server_refusal_without_reason(self):
        payload, _ = render(OUTER[0], name="named")
        self.assertEqual(set(payload), {"ok", "code", "acceptance", "error", "hint", "request_id"})
        self.assertIn("sb host stack list", payload["hint"])
        old = ServerTargetRefused(OUTER[0])
        self.assertEqual(execute.refusal_reason(old), (None, None))
        self.assertEqual(execute.refusal_code(old), OUTER[0])

    def test_old_client_parser_reads_the_outer_code_identically(self):
        # An old controller's parser keys only on code; protocol 29's additive
        # reason and locator do not change what it reads.
        refused = execute.ServerCLIExecRefused(OUTER[0], "fixed", reason="compose_file_drift", locator=DRIFT)
        receipt = {"ok": False, "code": execute.refusal_code(refused), "status": "refused",
                   "error": "fixed server exec could not be admitted; no job was accepted"}
        self.assertEqual(host_exec.named_refusal(receipt, execute.REFUSAL_CODES), OUTER[0])
        newer = {**receipt, "reason": "compose_file_drift", "locator": DRIFT}
        self.assertEqual(host_exec.named_refusal(newer, execute.REFUSAL_CODES), OUTER[0])

    def test_refusal_codes_are_unchanged_and_protocol_29_serves_every_older_controller(self):
        from sandbox.remote_runtime.protocol import CONTROL_PROTOCOL_OLDEST_SERVED, CONTROL_PROTOCOL_SPOKEN
        self.assertGreaterEqual(CONTROL_PROTOCOL_SPOKEN, 29)
        self.assertEqual(CONTROL_PROTOCOL_OLDEST_SERVED, 1)
        self.assertIn(OUTER[0], execute.REFUSAL_CODES)
        self.assertIn(OUTER[1], execute.REFUSAL_CODES)


class ExecThreadingTests(unittest.TestCase):
    def test_refusal_keeps_code_and_carries_only_closed_reason(self):
        refused = execute.ServerCLIExecRefused(OUTER[1], "fixed", reason="summary_missing", locator=DRIFT)
        self.assertEqual((refused.code, refused.reason, refused.locator), (OUTER[1], "summary_missing", None))
        bogus = execute.ServerCLIExecRefused(OUTER[1], "fixed", reason="/etc/passwd")
        self.assertEqual((bogus.reason, bogus.locator), (None, None))
        other = execute.ServerCLIExecRefused("host_exec_stdin_mismatch", "fixed", reason="summary_missing")
        self.assertEqual(execute.refusal_reason(other), (None, None))
        self.assertEqual(execute.refusal_code(refused), OUTER[1])
        self.assertEqual(str(refused), "fixed")

    def test_receiver_observation_keeps_outer_code_and_adds_reason(self):
        from tests.test_server_cli_no_source_exec import NoSourceReceiverTests
        case = NoSourceReceiverTests("receive")
        cases = ((selection.UNAVAILABLE, "compose_file_drift", DRIFT, selection.UNAVAILABLE),
                 (selection.BUSY, "recovery_operation_active", None, selection.BUSY),
                 ("host_server_target_changed", "selector_changed", None, OUTER[1]))
        for code, reason, locator, outer in cases:
            refusal = TargetRefusal(code, "server target evidence is missing, changed or uncertain")
            refusal.reason, refusal.locator = reason, locator
            with self.subTest(reason=reason), self.assertRaises(execute.ServerCLIExecRefused) as refused:
                case.receive(observations=[refusal])
            self.assertEqual(refused.exception.code, outer)
            self.assertEqual(execute.refusal_reason(refused.exception), (reason, locator))
            case.service.submit.assert_not_called()


class SelectorReasonTests(unittest.TestCase):
    """The real refusal branches name their own reason."""

    def setUp(self):
        self.fixture = owner_tests.ServerSelectionTests("selected")
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)

    def refused(self, **kwargs):
        with self.assertRaises(TargetRefusal) as refused:
            selection.read_owner_exec_selection(self.fixture.entry, **(kwargs or {"name": "named"}))
        return refused.exception.code, refused.exception.reason, refused.exception.locator

    def test_baseline_selects(self):
        self.assertEqual(self.fixture.selected().target.slug, "named")

    def test_apply_history_never_refuses_a_running_target(self):
        # Fragile-gates finding 3: exec needs the target's authority, the destroy/reap
        # fence and its running containers, not the apply's record of how it got there.
        f = self.fixture
        nested = f.source / "deploy/sandbox/compose.yml"
        nested.parent.mkdir(parents=True)
        nested.write_text("services: {}\n")
        f.labels[1:3] = [f"{nested},{f.override}", str(nested.parent)]
        original = f.process.side_effect
        def no_git(owner, command, **kwargs):
            self.assertFalse(command.startswith("git "), command)
            return original(owner, command, **kwargs)
        f.process.side_effect = no_git
        f.summary["last_apply"] = {"status": "failed"}
        f.published_commit = "a" * 40
        class Damaged(dict):
            unreadable = ("opaque",)
        f.state = Damaged(hosts={"old-alias/project/dev": {"operation": {"state": "running"}}})
        self.assertEqual(f.selected().target.slug, "named")

    def test_store_record_summary_and_recovery_branches(self):
        f = self.fixture
        cases = []
        f.lifetime["slug"] = "other"
        cases.append((self.refused(), (selection.UNAVAILABLE, "lifetime_record_missing", None)))
        f.lifetime["slug"] = "named"
        f.summary["project"] = "other"
        commit, f.lifetime["commit"] = f.lifetime["commit"], None
        cases.append((self.refused(), (selection.UNAVAILABLE, "summary_missing", None)))
        f.summary["project"], f.lifetime["commit"] = "project", commit
        f.lifetime["state"] = "reaping"
        cases.append((self.refused(), (selection.BUSY, "lifetime_not_active", None)))
        f.lifetime["state"] = "active"
        f.lifetime["copy_id"] = "bad"
        cases.append((self.refused(), (selection.UNAVAILABLE, "lifetime_record_invalid", None)))
        f.lifetime["copy_id"] = "1234abcd"
        f.labels[0] = "sandbox-host-other-dev"
        cases.append((self.refused(), (selection.UNAVAILABLE, "container_label_mismatch", None)))
        for got, expected in cases:
            self.assertEqual(got, expected)

    def test_truncated_store_is_named(self):
        from unittest.mock import patch
        with patch("sandbox.hosting.lifetime.hoststore.Store.peek",
                   return_value={"records": [], "invalid": [], "truncated": True}):
            self.assertEqual(self.refused(), (selection.UNAVAILABLE, "store_truncated", None))


if __name__ == "__main__":
    unittest.main()
