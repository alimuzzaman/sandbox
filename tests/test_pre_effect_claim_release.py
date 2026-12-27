"""Decision 0001 / spec 054: a claim is freed only on authoritative pre-effect proof.

``host apply`` drops its Phase A reservation only when admission never
started, or when a delivery attempt exists that holds no reservation and
recorded no effect while the target's generation and hosting operation are
unchanged. ``host stack up`` frees a fresh claim only when job-start refused
the submission before acceptance.
"""
from __future__ import annotations

import contextlib
import json
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from sandbox.commands import host_stack
from sandbox.commands import hosting as hosting_cmd
from sandbox.hosting import stack_registry
from sandbox.hosting.lifetime import client as lifetime_client
from sandbox.hosting.recovery.repository import (
    RESERVATION_FIELD, RecoveryRepository, new_reservation, pending_reservation,
    released_reservation, reservation_release_allowed, superseded_reservations,
)
from tests import test_host_stack as _stack_tests
from tests.test_hosting_state_lock_reservation import (
    ApplyHarness, FakeAttempt, checkpoint, first_choice_port, state_lock_is_free,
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

    def test_release_of_a_retry_restores_the_superseded_predecessor(self):
        crashed = new_reservation(None, operation_id="apply-crashed", loopback_port=18401,
                                  hostnames=["a.example.test"], machine_identity="a" * 24)
        record = {"generation": 1, "hosting_operation": {"request_id": "crashed"},
                  RESERVATION_FIELD: crashed}
        retry = new_reservation(record, operation_id="apply-retry", loopback_port=18402,
                                hostnames=["a.example.test"], machine_identity="a" * 24)
        self.assertEqual([item["operation_id"] for item in superseded_reservations(retry)],
                         ["apply-crashed"])
        self.assertEqual(released_reservation(retry), crashed)
        self.assertIsNone(released_reservation(crashed))
        # A third retry keeps the whole chain, oldest first, and unwinds one step.
        third = new_reservation({**record, RESERVATION_FIELD: retry}, operation_id="apply-third",
                                loopback_port=18403, hostnames=[], machine_identity=None)
        self.assertEqual([item["operation_id"] for item in superseded_reservations(third)],
                         ["apply-crashed", "apply-retry"])
        self.assertEqual(released_reservation(third)["operation_id"], "apply-retry")
        self.assertEqual(superseded_reservations(released_reservation(third)), [crashed])

    def test_finish_reservation_puts_the_predecessor_back(self):
        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            repository = RecoveryRepository(Path(directory) / "hosts.json", Path(directory) / "locks")
            crashed = new_reservation(None, operation_id="apply-crashed", loopback_port=18401,
                                      hostnames=["a.example.test"], machine_identity="a" * 24)
            record = {"generation": 1, RESERVATION_FIELD: crashed}
            retry = new_reservation(record, operation_id="apply-retry", loopback_port=18402,
                                    hostnames=["a.example.test"], machine_identity="a" * 24)
            repository._write({"version": 1, "hosts": {"r/a/production": {
                "generation": 1, RESERVATION_FIELD: retry}}})
            self.assertEqual(repository.finish_reservation(
                "r/a/production", retry, succeeded=False,
                proof={"admission": "not_accepted", "effects_started": False}), "restored")
            self.assertEqual(pending_reservation(
                repository.load()["hosts"]["r/a/production"]), crashed)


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
    second_controller = _stack_tests.StackCommandTests.second_controller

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


    def _remote_ports(self):
        records = self.remote_records()
        return {key: dict(record.stack.ports) for key, record in records.items()
                if key.endswith("-demo-sandbox")}

    def _fail_store_op(self, op, *, after=0):
        """Make the remote store fail ``op`` after ``after`` successful calls of it."""
        real_call = lifetime_client.StoreClient.call
        seen = {"count": 0}

        def call(store, name, **fields):
            if name == op:
                seen["count"] += 1
                if seen["count"] > after:
                    raise host_stack.hosting.HostingError("the remote lifetime store is unreachable")
            return real_call(store, name, **fields)
        return patch.object(lifetime_client.StoreClient, "call", call)

    def test_rollback_needs_positive_confirmation_before_removing_local_evidence(self):
        draft = {"compose_project": "demo", "copy_id": "same", "ports": {"web": 18700},
                 "hostnames": ["demo.example.test"], "ref": "dev", "ref_branch": "dev", "commit": "a" * 40}
        for fresh, reply in ((True, {}), (True, {"released": False}), (False, {}),
                             (False, {"new": False, "record": {k: v for k, v in draft.items() if k != "ref_branch"}}),
                             (False, {"new": False, "record": dict(draft, ref_branch="another")}),
                             (False, {"new": False, "record": dict(draft, ports={})}),
                             (False, {"new": False, "record": dict(draft, copy_id="other")})):
            with self.subTest(reply=reply), patch.object(lifetime_client.StoreClient, "call", return_value=reply):
                self.assertFalse(host_stack._rollback_remote_claim(
                    lifetime_client.StoreClient(self._store_runner, self.owner),
                    {"new": fresh, "record": draft}, "demo", {"record": draft}))

    def test_failed_remote_release_keeps_local_recovery_evidence(self):
        """A fresh refusal whose remote release fails keeps the record, worktree and manifest."""
        refusal = host_stack.StackCommandError(host_stack.SUBMISSION_FAILED, "refused")
        with self._fail_store_op("release"), \
                patch.object(host_stack, "_submit", side_effect=refusal), \
                self.assertRaises(host_stack.StackCommandError):
            host_stack._up(self.args("up", confirm=True))
        record = stack_registry.read()["stacks"]["r/demo"]
        self.assertEqual(record["last_apply"]["status"], "refused")
        self.assertEqual(record["last_apply"]["claim_rollback"], "failed")
        self.assertTrue(record["worktrees"])
        self.assertTrue(Path(record["worktrees"][0]).exists())
        self.assertTrue((stack_registry.stack_dir("demo") / "sandbox.hosting.yml").exists())
        # Local and remote agree: the claim is still there with the same ports.
        self.assertEqual(list(self._remote_ports().values()), [record["ports"]])

    def test_refused_reapply_restores_the_remote_claim(self):
        """The remote owner-store record goes back to the ports it held before."""
        with patch.object(host_stack, "_submit", return_value="job-1"):
            host_stack._up(self.args("up", confirm=True))
        before = stack_registry.read()["stacks"]["r/demo"]
        remote_before = self._remote_ports()
        refusal = host_stack.StackCommandError(host_stack.SUBMISSION_FAILED, "refused")
        with patch.object(host_stack, "job_view", return_value={"lifecycle": "succeeded"}), \
                patch.object(host_stack, "_submit", side_effect=refusal), \
                self.assertRaises(host_stack.StackCommandError):
            host_stack._up(self.args("up", confirm=True, port=["mailpit=18999"]))
        after = stack_registry.read()["stacks"]["r/demo"]
        self.assertEqual(after["ports"], before["ports"])
        self.assertEqual(after["last_apply"]["claim_rollback"], "restored")
        self.assertEqual(self._remote_ports(), remote_before)

    def test_refused_reapply_whose_restore_fails_keeps_matching_evidence(self):
        with patch.object(host_stack, "_submit", return_value="job-1"):
            host_stack._up(self.args("up", confirm=True))
        before = stack_registry.read()["stacks"]["r/demo"]
        refusal = host_stack.StackCommandError(host_stack.SUBMISSION_FAILED, "refused")
        with self._fail_store_op("claim", after=1), \
                patch.object(host_stack, "job_view", return_value={"lifecycle": "succeeded"}), \
                patch.object(host_stack, "_submit", side_effect=refusal), \
                self.assertRaises(host_stack.StackCommandError):
            host_stack._up(self.args("up", confirm=True, port=["mailpit=18999"]))
        after = stack_registry.read()["stacks"]["r/demo"]
        self.assertEqual(after["last_apply"]["status"], "refused")
        self.assertEqual(after["last_apply"]["claim_rollback"], "failed")
        self.assertEqual(after["ports"]["mailpit"], 18999)
        self.assertEqual(list(self._remote_ports().values()), [after["ports"]])
        self.assertTrue(set(before["worktrees"]) < set(after["worktrees"]))

    def test_plan_refuses_a_hostname_another_apply_has_reserved(self):
        hostnames = host_stack._up(self.args("up", plan=True))["hostnames"]
        for key, codes in (("r/other-project/production",
                            {"hostname_owned_by_other_project", "hostname_reserved"}),
                           ("r/xspeed-hub-demo/production", {"hostname_reserved"}),
                           ("alias/xspeed-hub-demo/production", {"hostname_reserved"})):
            with self.subTest(key=key):
                state = {"version": 1, "hosts": {key: {RESERVATION_FIELD: new_reservation(
                    None, operation_id="apply-other", loopback_port=18650,
                    hostnames=hostnames[:1], machine_identity="a" * 24)}}}
                with patch.object(host_stack.hosting, "load_host_state", return_value=state), \
                        self.assertRaises(host_stack.hosting.HostingRefusal) as caught:
                    host_stack._up(self.args("up", plan=True))
                self.assertIn(caught.exception.code, codes)

    # -- Sol P1: stack up and host apply share one hostname claim step ---------

    def _shared_state(self):
        """One recovery repository both commands use, under the test runtime."""
        repository = host_stack._recovery_repository()
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(host_stack.hosting, "load_host_state",
                                         side_effect=lambda *_a: repository.load()))
        return repository

    def test_apply_reserving_a_name_mid_stack_up_refuses_and_rolls_back(self):
        hostnames = host_stack._up(self.args("up", plan=True))["hostnames"]
        repository = self._shared_state()
        real_add = host_stack._add_worktree

        def add_then_rival_apply(*args, **kwargs):
            path = real_add(*args, **kwargs)
            # An ordinary `host apply` Phase A lands after stack up's first check.
            with repository.state_lock(timeout_seconds=5):
                state = repository.load()
                state["hosts"]["r/other-project/production"] = {RESERVATION_FIELD: new_reservation(
                    None, operation_id="apply-rival", loopback_port=18650,
                    hostnames=hostnames[:1], machine_identity="a" * 24)}
                repository._write(state)
            return path

        with patch.object(host_stack, "_add_worktree", side_effect=add_then_rival_apply), \
                patch.object(host_stack, "_submit") as submit, \
                self.assertRaises(host_stack.hosting.HostingRefusal) as caught:
            host_stack._up(self.args("up", confirm=True))
        self.assertIn(caught.exception.code, {"hostname_owned_by_other_project", "hostname_reserved"})
        submit.assert_not_called()
        self.assertNotIn("r/demo", stack_registry.read()["stacks"])
        self.assertEqual(self._remote_stack(), [])
        self.assertFalse((stack_registry.stack_dir("demo") / "sandbox.hosting.yml").exists())
        source = stack_registry.stack_dir("demo") / "source"
        self.assertEqual(list(source.iterdir()) if source.exists() else [], [])

    def test_stack_record_is_saved_under_the_state_lock_apply_checks_under(self):
        repository = self._shared_state()
        real_put = stack_registry.Registry.put
        lock_free = []

        def put(registry, record):
            lock_free.append(state_lock_is_free(repository))
            return real_put(registry, record)

        with patch.object(stack_registry.Registry, "put", put), \
                patch.object(host_stack, "_submit", return_value="job-1"):
            result = host_stack._up(self.args("up", confirm=True))
        # The first put (the one that makes the names visible) runs with the lock held.
        self.assertFalse(lock_free[0])
        # From then on `host apply` Phase A refuses the stack's names.
        validated = {"project": "other-project", "environment": "production",
                     "routes": [{"hostname": result["hostnames"][0]}]}
        with self.assertRaises(host_stack.hosting.HostingRefusal) as caught:
            hosting_cmd._assert_host_apply_names(
                repository.load(), "r/other-project/production", "r", validated, {})
        self.assertEqual(caught.exception.code, "hostname_owned_by_other_project")

    # -- Sol P1: remote claim rollback is compare-and-swap -------------------

    def _capture_claims(self):
        captured = []
        real_call = lifetime_client.StoreClient.call

        def call(store, op, **fields):
            result = real_call(store, op, **fields)
            if op == "claim":
                captured.append((store, result))
            return result
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(lifetime_client.StoreClient, "call", call))
        return captured

    def test_fresh_rollback_never_releases_a_replacement_copy(self):
        captured = self._capture_claims()
        with patch.object(host_stack, "_submit", return_value="job-1"):
            host_stack._up(self.args("up", confirm=True))
        store, claimed = captured[0]
        self.assertTrue(claimed["new"])
        compose = claimed["record"]["compose_project"]
        # The same owner replaces this copy with another before the rollback runs.
        store.call("release", compose_project=compose, copy_id=claimed["record"]["copy_id"])
        replacement = dict(claimed["record"], copy_id="0badc0de")
        store.call("claim", record=replacement, explicit_copy=True)
        self.assertFalse(host_stack._rollback_remote_claim(store, claimed, compose, None))
        host_stack._release_fresh_claim(store, claimed, compose)
        self.assertEqual(self.remote_records()[compose].stack.copy_id, "0badc0de")
        # A later run of the same copy (newer ports) is not released either.
        store.call("release", compose_project=compose, copy_id="0badc0de")
        store.call("claim", record=dict(claimed["record"], ports={"mailpit": 18999}))
        self.assertFalse(host_stack._rollback_remote_claim(store, claimed, compose, None))
        self.assertEqual(self.remote_records()[compose].stack.ports, {"mailpit": 18999})

    def test_reapply_rollback_never_overwrites_a_newer_claim(self):
        captured = self._capture_claims()
        with patch.object(host_stack, "_submit", return_value="job-1"):
            host_stack._up(self.args("up", confirm=True))
        with patch.object(host_stack, "job_view", return_value={"lifecycle": "succeeded"}), \
                patch.object(host_stack, "_submit", return_value="job-2"):
            host_stack._up(self.args("up", confirm=True, port=["mailpit=18998"]))
        first, (store, second) = captured[0][1], captured[1]
        self.assertFalse(second["new"])
        compose = second["record"]["compose_project"]
        restore = {"record": first["record"], "explicit_copy": False, "legacy": False,
                   "lifetime_explicit": False, "new_ttl": False}
        # A third run claims newer ports before the second run's rollback.
        with patch.object(host_stack, "job_view", return_value={"lifecycle": "succeeded"}), \
                patch.object(host_stack, "_submit", return_value="job-3"):
            host_stack._up(self.args("up", confirm=True, port=["mailpit=18997"]))
        self.assertFalse(host_stack._rollback_remote_claim(store, second, compose, restore))
        self.assertEqual(self.remote_records()[compose].stack.ports["mailpit"], 18997)
        # Against the exact claim it wrote, the same rollback restores.
        third = captured[2][1]
        self.assertTrue(host_stack._rollback_remote_claim(store, third, compose, restore))
        self.assertEqual(self.remote_records()[compose].stack.ports, first["record"]["ports"])

    def test_joined_list_rows_name_claim_time_provenance(self):
        with patch.object(host_stack, "_submit", return_value="job-1"):
            host_stack._up(self.args("up", confirm=True))
        self.second_controller()
        row = host_stack._list(self.args("list"))["stacks"][0]
        self.assertNotIn("commit_source", row)
        self.entry["joined"] = True
        row = host_stack._list(self.args("list"))["stacks"][0]
        self.assertFalse(row["mine"])
        self.assertEqual(row["commit_source"], "claim")
        self.assertEqual(row["last_apply_source"], "unavailable_joined")

    def test_joined_list_reads_server_delivered_commit_and_last_apply(self):
        import sqlite3
        with patch.object(host_stack, "_submit", return_value="job-1"):
            host_stack._up(self.args("up", confirm=True))
        records = self.remote_records()
        compose, record = next(iter(records.items()))
        copy_id = record.stack.copy_id
        delivered = "1" * 40
        failed_claim = "2" * 40
        # Populate the remote host's server-side stack registry and job ledger.
        stacks_dir = self.remote_home / "runtime" / "stacks"
        stacks_dir.mkdir(parents=True, exist_ok=True)
        key = f"r/{record.stack.slug}"
        (stacks_dir / "registry.json").write_text(json.dumps({
            "version": 1,
            "stacks": {
                key: {
                    "remote": "r", "slug": record.stack.slug,
                    "project": record.project, "environment": record.environment,
                    "copy_id": copy_id, "commit": delivered,
                    "manifest": "/srv/stacks/demo/sandbox.hosting.yml",
                    "uses": ["companion-a"],
                    "last_apply": {
                        "job_id": "job-failed-2", "request_id": "req-2",
                        "commit": failed_claim, "status": "submitted", "submitted_at": 1700000000,
                    },
                }
            },
        }), encoding="utf-8")
        jobs_dir = self.remote_home / "runtime" / "jobs"
        jobs_dir.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(jobs_dir / "registry.sqlite3"))
        try:
            conn.execute("CREATE TABLE jobs (job_id TEXT PRIMARY KEY, lifecycle TEXT, finished_at TEXT)")
            conn.execute("INSERT INTO jobs VALUES (?, ?, ?)",
                         ("job-failed-2", "failed", "2026-12-08T08:00:00Z"))
            conn.commit()
        finally:
            conn.close()

        self.second_controller()
        self.entry["joined"] = True
        row = host_stack._list(self.args("list"))["stacks"][0]
        self.assertFalse(row["mine"])
        self.assertEqual(row["commit"], delivered)
        self.assertEqual(row["commit_source"], "server")
        self.assertEqual(row["last_apply_source"], "server")
        self.assertEqual(row["manifest"], "/srv/stacks/demo/sandbox.hosting.yml")
        self.assertEqual(row["uses"], ["companion-a"])
        self.assertEqual(row["last_apply"]["status"], "failed")
        self.assertEqual(row["last_apply"]["commit"], failed_claim)
        self.assertEqual(row["last_apply"]["at"], "2026-12-08T08:00:00Z")

        # When the job succeeded, delivered_commit prefers last_apply.commit.
        conn = sqlite3.connect(str(jobs_dir / "registry.sqlite3"))
        try:
            conn.execute("UPDATE jobs SET lifecycle='succeeded', finished_at='2026-12-08T08:05:00Z' WHERE job_id='job-failed-2'")
            conn.commit()
        finally:
            conn.close()
        row2 = host_stack._list(self.args("list"))["stacks"][0]
        self.assertEqual(row2["commit"], failed_claim)
        self.assertEqual(row2["last_apply"]["status"], "succeeded")

        # A stale server registry record for a different copy_id is ignored.
        reg = json.loads((stacks_dir / "registry.json").read_text(encoding="utf-8"))
        reg["stacks"][key]["copy_id"] = "deadbeef"
        (stacks_dir / "registry.json").write_text(json.dumps(reg), encoding="utf-8")
        row3 = host_stack._list(self.args("list"))["stacks"][0]
        self.assertIsNone(row3["last_apply"])
        self.assertEqual(row3["commit_source"], "claim")
        self.assertEqual(row3["last_apply_source"], "unavailable_joined")


class StackPortAndSubmitTests(unittest.TestCase):
    def test_reserved_ports_span_every_remote_name_and_superseded_claims(self):
        older = new_reservation(None, operation_id="apply-a", loopback_port=18701,
                                hostnames=[], machine_identity="a" * 24)
        state = {"version": 1, "hosts": {
            "r/one/production": {"loopback_port": 18700},
            # Another registration name for the same physical machine.
            "alias/two/production": {"loopback_port": 18710, RESERVATION_FIELD: new_reservation(
                {RESERVATION_FIELD: older}, operation_id="apply-b", loopback_port=18711,
                hostnames=[], machine_identity="a" * 24)}}}
        self.assertEqual(host_stack._reserved_loopback_ports(state, "r"),
                         {18700, 18701, 18710, 18711})

    def submit_code(self, payload, returncode=1):
        completed = subprocess.CompletedProcess([], returncode, json.dumps(payload) + "\n", "")
        with patch.object(host_stack.subprocess, "run", return_value=completed), \
                self.assertRaises(host_stack.StackCommandError) as caught:
            host_stack._submit(["sb", "job-start"])
        return caught.exception.code

    def test_only_a_consistent_refusal_is_authoritative(self):
        self.assertEqual(self.submit_code({"ok": False, "status": "refused", "code": "busy"}),
                         host_stack.SUBMISSION_FAILED)
        for payload in ({"ok": True, "status": "refused"}, {"status": "refused"},
                        {"ok": "false", "status": "refused"}):
            with self.subTest(payload=payload):
                self.assertEqual(self.submit_code(payload), host_stack.SUBMISSION_UNKNOWN)

    def test_hoststore_claim_returns_atomic_previous_record_for_rollback(self):
        import tempfile
        from sandbox.hosting.lifetime import hoststore
        with tempfile.TemporaryDirectory() as directory:
            store = hoststore.Store(Path(directory))
            store.root.mkdir(parents=True, exist_ok=True)
            store.free_bytes = lambda: 100 * 1024 ** 3
            now = 1_750_000_000
            ts0 = "2026-12-06T00:00:00Z"
            ts_exp = "2026-12-07T00:00:00Z"
            owner = {"controller": "a" * 32, "label": "alice"}
            first = {
                "schema_version": 1, "compose_project": "sandbox-host-demo-sandbox",
                "project": "demo", "environment": "sandbox",
                "kind": "stack", "slug": "demo", "copy_id": "01234567",
                "owner": owner, "lifetime": "temporary",
                "lifetime_source": "default", "state": "active",
                "ttl_seconds": 86400, "expires_at": ts_exp, "created_at": ts0,
                "updated_at": ts0, "ports": {"app": 18100}, "hostnames": ["a.test"],
                "ref": "main", "ref_branch": "main", "commit": "a" * 40,
                "template": "sandbox.hosting.yml",
                "repo": "demo", "dev_branch": "main", "canonical": False,
            }
            req1 = {"caller": owner, "record": first}
            res1 = hoststore._claim(store, req1, now, write=True)
            self.assertNotIn("previous_record", res1)
            # Another controller updates copy-1 to port 18101 before our re-apply claims 18102.
            intervening = dict(first, ports={"app": 18101}, hostnames=["b.test"],
                               commit="b" * 40, updated_at="2026-12-06T00:00:05Z")
            hoststore._claim(store, {"caller": owner, "record": intervening}, now + 5, write=True)
            second = dict(first, ports={"app": 18102}, hostnames=["c.test"],
                          commit="c" * 40, updated_at="2026-12-06T00:00:10Z")
            res2 = hoststore._claim(store, {"caller": owner, "record": second}, now + 10, write=True)
            self.assertEqual(res2["previous_record"]["ports"], {"app": 18101})
            self.assertEqual(res2["previous_record"]["hostnames"], ["b.test"])
            self.assertEqual(res2["previous_record"]["commit"], "b" * 40)


if __name__ == "__main__":
    unittest.main()
