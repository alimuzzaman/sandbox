"""Decision 0001 / spec 054: a claim is freed only on authoritative pre-effect proof.

``host apply`` drops its Phase A reservation only when admission never
started, or when a delivery attempt exists that holds no reservation and
recorded no effect while the target's generation and hosting operation are
unchanged. ``host stack up`` frees a fresh claim only when job-start refused
the submission before acceptance.
"""
from __future__ import annotations

import unittest
from unittest.mock import patch

from sandbox.commands import host_stack
from sandbox.hosting import stack_registry
from sandbox.hosting.recovery.repository import (
    RESERVATION_FIELD, new_reservation, pending_reservation, reservation_release_allowed,
)
from tests import test_host_stack as _stack_tests
from tests.test_hosting_state_lock_reservation import (
    ApplyHarness, FakeAttempt, checkpoint, first_choice_port,
)


def _reserved(record=None, **changes):
    reservation = new_reservation(record, operation_id="apply-1", loopback_port=18400,
                                  hostnames=["a.example.test"], machine_identity="a" * 24)
    fresh = dict(record or {})
    fresh[RESERVATION_FIELD] = reservation
    fresh.update(changes)
    return reservation, fresh


class ReleaseDecisionTests(unittest.TestCase):
    def test_refused_admission_releases(self):
        reservation, fresh = _reserved()
        self.assertTrue(reservation_release_allowed(
            reservation, fresh, {"admission": "refused", "effects_started": False}))

    def test_no_effects_with_unchanged_ownership_releases(self):
        reservation, fresh = _reserved({"generation": 3, "hosting_operation": {"request_id": "old"}})
        self.assertTrue(reservation_release_allowed(
            reservation, fresh, {"admission": "not_accepted", "effects_started": False}))

    def test_unknown_or_started_outcomes_keep_the_claim(self):
        reservation, fresh = _reserved({"generation": 3})
        for proof in (None, {}, {"admission": "acceptance_unknown", "effects_started": None},
                      {"admission": "accepted", "effects_started": None},
                      {"admission": "not_accepted", "effects_started": True},
                      {"admission": "not_accepted", "effects_started": None}):
            with self.subTest(proof=proof):
                self.assertFalse(reservation_release_allowed(reservation, fresh, proof))

    def test_changed_ownership_or_fence_keeps_the_claim(self):
        base = {"generation": 3, "hosting_operation": {"request_id": "old"}}
        proof = {"admission": "refused", "effects_started": False}
        for label, changes in (
                ("generation", {"generation": 4}),
                ("operation", {"hosting_operation": {"request_id": "new"}}),
                ("active", {"active_operation": {"action": "recover"}}),
                ("uncertain", {"recovery_uncertainty": {"request_id": "x"}})):
            with self.subTest(label=label):
                reservation, fresh = _reserved(base, **changes)
                self.assertFalse(reservation_release_allowed(reservation, fresh, proof))
        reservation, fresh = _reserved(base)
        other, _ = _reserved(base)
        other["operation_id"] = "apply-2"
        self.assertFalse(reservation_release_allowed(other, fresh, proof))


class ApplyClaimReleaseTests(unittest.TestCase):
    def setUp(self):
        self.harness = ApplyHarness(self)
        self.directory = self.harness.target("alpha", "alpha.example.test")

    def fail_with(self, effect):
        self.harness.effects["alpha"] = effect
        payload = self.harness.apply(self.directory)
        self.assertFalse(payload.get("ok"), payload)
        return payload

    def test_refusal_before_admission_frees_a_fresh_claim_for_retry(self):
        """(a) First apply refused before admission: no record, port free again."""
        def refuse(validated, runtime, state, kwargs):
            raise host_stack.hosting.HostingError("missing hosting secrets: TOKEN")
        payload = self.fail_with(refuse)
        self.assertEqual(payload["admission_state"], "not_admitted")
        self.assertIsNone(self.harness.record("alpha"))
        del self.harness.effects["alpha"]
        retried = self.harness.apply(self.directory)
        self.assertTrue(retried.get("ok"), retried)
        self.assertEqual(self.harness.record("alpha")["loopback_port"], first_choice_port("alpha"))

    def test_refusal_on_reapply_keeps_the_existing_claim(self):
        """(a) A re-apply refused before admission keeps its saved port and names."""
        self.assertTrue(self.harness.apply(self.directory).get("ok"))
        saved = self.harness.record("alpha")

        def refuse(validated, runtime, state, kwargs):
            raise host_stack.hosting.HostingError("missing hosting secrets: TOKEN")
        self.fail_with(refuse)
        record = self.harness.record("alpha")
        self.assertNotIn(RESERVATION_FIELD, record)
        self.assertEqual(record, saved)

    def test_acceptance_unknown_keeps_the_port_and_record(self):
        """(b) An admission write whose read-back failed stays fenced."""
        def unknown(validated, runtime, state, kwargs):
            kwargs["delivery_holder"]["attempt"] = FakeAttempt()
            checkpoint(state, runtime, kwargs, hosting_operation={"request_id": "req-1"})
            raise host_stack.hosting.HostingError("recovery_receipt_unavailable")
        payload = self.fail_with(unknown)
        self.assertEqual(payload["admission_state"], "unknown")
        reservation = pending_reservation(self.harness.record("alpha"))
        self.assertIsNotNone(reservation)
        self.assertEqual(reservation["loopback_port"], first_choice_port("alpha"))

    def test_committed_admission_keeps_the_claim(self):
        def admitted(validated, runtime, state, kwargs):
            kwargs["delivery_holder"]["attempt"] = FakeAttempt(reserved=True)
            kwargs["delivery_holder"]["admission_committed"] = True
            checkpoint(state, runtime, kwargs, hosting_operation={"request_id": "req-1"})
            raise host_stack.hosting.HostingError("compose build failed")
        self.fail_with(admitted)
        self.assertIsNotNone(pending_reservation(self.harness.record("alpha")))

    def test_no_effects_and_unchanged_ownership_releases(self):
        """(c) An attempt that recorded nothing and wrote nothing frees the claim."""
        def predecessor_missing(validated, runtime, state, kwargs):
            kwargs["delivery_holder"]["attempt"] = FakeAttempt()
            raise host_stack.hosting.HostingError("required_evidence_missing")
        self.fail_with(predecessor_missing)
        self.assertIsNone(self.harness.record("alpha"))

    def test_started_effects_keep_the_claim(self):
        """(c) effects_started: an attempt with a recorded effect stays fenced."""
        def started(validated, runtime, state, kwargs):
            kwargs["delivery_holder"]["attempt"] = FakeAttempt(
                effects=[{"name": "source_publish", "state": "unknown"}])
            raise host_stack.hosting.HostingError("source push failed")
        self.fail_with(started)
        self.assertIsNotNone(pending_reservation(self.harness.record("alpha")))

    def test_changed_generation_keeps_the_claim(self):
        """(c) No recorded effect, but the record's generation moved: stays fenced."""
        def moved(validated, runtime, state, kwargs):
            kwargs["delivery_holder"]["attempt"] = FakeAttempt()
            checkpoint(state, runtime, kwargs, generation=5)
            raise host_stack.hosting.HostingError("required_evidence_missing")
        self.fail_with(moved)
        record = self.harness.record("alpha")
        self.assertEqual(record["generation"], 5)
        self.assertIsNotNone(pending_reservation(record))


class StackSubmissionReleaseTests(unittest.TestCase):
    # The host_stack command fixture, reused without re-running its tests here.
    setUp = _stack_tests.StackCommandTests.setUp
    _store_runner = _stack_tests.StackCommandTests._store_runner
    remote_records = _stack_tests.StackCommandTests.remote_records
    args = _stack_tests.StackCommandTests.args

    def _remote_stack(self):
        """The remote lifetime claims of stack ``demo`` (keyed by Compose project)."""
        return sorted(key for key in self.remote_records() if key.endswith("-demo-sandbox"))

    def test_refused_first_submission_frees_its_fresh_claims(self):
        """(a) job-start refused before acceptance: ports and remote claim are free."""
        refusal = host_stack.StackCommandError(host_stack.SUBMISSION_FAILED, "refused")
        with patch.object(host_stack, "_submit", side_effect=refusal), \
                self.assertRaises(host_stack.StackCommandError):
            host_stack._up(self.args("up", confirm=True))
        self.assertNotIn("r/demo", stack_registry.read()["stacks"])
        self.assertEqual(self._remote_stack(), [])
        manifest = stack_registry.stack_dir("demo") / "sandbox.hosting.yml"
        self.assertFalse(manifest.exists())
        source = stack_registry.stack_dir("demo") / "source"
        self.assertEqual(list(source.iterdir()) if source.exists() else [], [])
        with patch.object(host_stack, "_submit", return_value="job-1"):
            result = host_stack._up(self.args("up", confirm=True))
        self.assertIn("mailpit", result["ports"])
        self.assertNotEqual(self._remote_stack(), [])
        self.assertEqual(stack_registry.read()["stacks"]["r/demo"]["last_apply"]["status"], "submitted")

    def test_refused_reapply_keeps_the_claims_it_already_held(self):
        """(a) A re-apply refused before acceptance keeps the earlier ports and worktrees."""
        with patch.object(host_stack, "_submit", return_value="job-1"):
            host_stack._up(self.args("up", confirm=True))
        before = stack_registry.read()["stacks"]["r/demo"]
        refusal = host_stack.StackCommandError(host_stack.SUBMISSION_FAILED, "refused")
        with patch.object(host_stack, "job_view", return_value={"lifecycle": "succeeded"}), \
                patch.object(host_stack, "_submit", side_effect=refusal), \
                self.assertRaises(host_stack.StackCommandError):
            host_stack._up(self.args("up", confirm=True))
        after = stack_registry.read()["stacks"]["r/demo"]
        self.assertEqual(after["ports"], before["ports"])
        self.assertEqual(after["worktrees"], before["worktrees"])
        self.assertEqual(after["hostnames"], before["hostnames"])
        self.assertEqual(after["last_apply"]["status"], "refused")
        self.assertNotEqual(self._remote_stack(), [])

    def test_unknown_acceptance_keeps_ports_and_record(self):
        """(b) SUBMISSION_UNKNOWN keeps the ports, record and remote claim fenced."""
        unknown = host_stack.StackCommandError(host_stack.SUBMISSION_UNKNOWN, "no receipt")
        with patch.object(host_stack, "_submit", side_effect=unknown), \
                self.assertRaises(host_stack.StackCommandError):
            host_stack._up(self.args("up", confirm=True))
        record = stack_registry.read()["stacks"]["r/demo"]
        self.assertEqual(record["last_apply"]["status"], "acceptance_unknown")
        self.assertIn("mailpit", record["ports"])
        self.assertTrue(record["worktrees"])
        self.assertNotEqual(self._remote_stack(), [])


if __name__ == "__main__":
    unittest.main()
