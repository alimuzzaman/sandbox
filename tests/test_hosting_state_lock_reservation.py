"""Decision 0001: per-target state commits and the host apply reservation.

The apply tests drive the real ``cmd_host`` apply block (Phase A reserve,
Phase B effects, Phase C commit/drop) against a real ``RecoveryRepository``
on a temporary directory. Only the remote probes and the delivery body
(``_apply_host``) are replaced.
"""
from __future__ import annotations

import contextlib
import json
import subprocess
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

import sandbox.core._hosting as hosting
from sandbox.commands import hosting as hosting_cmd
from sandbox.hosting import destroy, panel_records, stack_registry
from sandbox.hosting.recovery import repository as repository_module
from sandbox.hosting.recovery.repository import (
    RESERVATION_FIELD, RecoveryRepository, new_reservation, pending_reservation,
    superseded_reservations,
)
from sandbox.hosting.state_partition import layout
from tests import test_host_recovery_service as _recovery_tests

REMOTE = "r1"
ENVIRONMENT = "production"
MACHINE = "a" * 24
ENTRY = {"name": REMOTE, "host": "h", "user": "u", "front_door": "nginx"}


def target_key(project: str, environment: str = ENVIRONMENT) -> str:
    return f"{REMOTE}/{project}/{environment}"


def first_choice_port(project: str, environment: str = ENVIRONMENT) -> int:
    return hosting.allocate_loopback_port({"version": 1, "hosts": {}},
                                          target_key(project, environment))


def colliding_project(project: str, environment: str = ENVIRONMENT) -> str:
    """Another project whose first-choice loopback port equals ``project``'s."""
    wanted = first_choice_port(project, environment)
    for index in range(200000):
        name = f"proj{index}"
        if name != project and first_choice_port(name, environment) == wanted:
            return name
    raise AssertionError("no colliding project name found")


def fake_desired_runtime(validated, remote_name, state=None, **_kwargs):
    key = hosting.state_key(remote_name, validated)
    port = hosting.allocate_loopback_port(state or {"version": 1, "hosts": {}}, key)
    return {"key": key, "loopback_port": port}


class _Recorder:
    def __init__(self, *_args, **_kwargs):
        pass

    def run(self, callback):
        return callback()


class FakeAttempt:
    """The delivery attempt fields the apply failure path reads."""

    def __init__(self, *, reserved=False, effects=()):
        self.reserved = reserved
        self.operation = {"operation_id": "op-fake", "effects": list(effects),
                          "finished_at": None, "phase": "admitted"}

    def finish(self, *_args, **_kwargs):
        return None


class ApplyHarness:
    """Runs ``sb host apply --json`` for synthetic targets on one remote."""

    def __init__(self, test: unittest.TestCase):
        self.test = test
        directory = tempfile.TemporaryDirectory()
        test.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.repository = RecoveryRepository(self.root / "hosts.json", self.root / "locks")
        self.validated: dict[str, dict] = {}
        self.effects: dict[str, object] = {}
        self.output: list[str] = []
        self._output_lock = threading.Lock()
        stack = contextlib.ExitStack()
        test.addCleanup(stack.close)

        def patch(target, name, **kwargs):
            return stack.enter_context(mock.patch.object(target, name, **kwargs))

        patch(hosting_cmd, "RecoveryRepository", side_effect=lambda *_a, **_k: self.repository)
        patch(repository_module, "RecoveryRepository", side_effect=lambda *_a, **_k: self.repository)
        patch(hosting, "load_host_state", side_effect=lambda *_a: self.repository.load())
        patch(hosting, "validate_manifest",
              side_effect=lambda project_dir, _environment: self.validated[project_dir])
        patch(hosting, "desired_runtime", side_effect=fake_desired_runtime)
        patch(hosting, "external_dns_hostnames", return_value=[])
        patch(hosting_cmd.remote, "registered_remote_lock",
              side_effect=lambda *_a, **_k: contextlib.nullcontext())
        patch(hosting_cmd, "host_target", return_value=dict(ENTRY))
        patch(hosting_cmd, "_assert_login_service_applicable", return_value=None)
        patch(hosting_cmd, "_submit_existing_owner_apply", return_value=False)
        patch(hosting_cmd, "_validate_apply_source", return_value="main")
        patch(hosting_cmd, "_host_recovery_eligibility", return_value={"eligible": True})
        patch(hosting_cmd, "_coverage_decision", return_value={"mode": "exact"})
        patch(hosting_cmd, "_guarded_host_apply_plan", return_value={"records": []})
        patch(hosting_cmd, "_host_edge_preflight", return_value=None)
        patch(hosting_cmd, "_host_port_observation", return_value={
            "identity": {"target": MACHINE, "uid": 1000, "home": "/srv/sandbox"},
            "engine_id": "engine-1"})
        patch(hosting_cmd, "_hold_controller_awake",
              side_effect=lambda *_a, **_k: contextlib.nullcontext())
        patch(hosting_cmd, "_apply_host", side_effect=self._apply)
        patch(hosting_cmd, "_record_target_apply", return_value=None)
        patch(hosting_cmd, "print", create=True, side_effect=self._print)
        patch(panel_records, "SummaryRecorder", new=_Recorder)
        patch(panel_records, "stack_record_for", return_value=None)
        patch(stack_registry, "read", return_value={"version": 1, "stacks": {}})

    # -- fixture --------------------------------------------------------------

    def target(self, project: str, hostname: str, environment: str = ENVIRONMENT) -> str:
        directory = f"{project}-{environment}"
        self.validated[directory] = {
            "project": project, "environment": environment,
            "routes": [{"hostname": hostname}],
            "project_root": f"/synthetic/{project}", "manifest_root": f"/synthetic/{project}",
            "compose": {"service": "web", "container_port": 8080}}
        return directory

    def _print(self, *values, **_kwargs):
        with self._output_lock:
            self.output.append(" ".join(str(value) for value in values))

    def _apply(self, validated, entry, remote_name, runtime, state, *args, **kwargs):
        effect = self.effects.get(validated["project"], deliver)
        return effect(validated, runtime, state, kwargs)

    def apply(self, directory: str) -> dict:
        """Run one apply; returns the JSON envelope it printed."""
        project = self.validated[directory]["project"]
        environment = self.validated[directory]["environment"]
        args = types.SimpleNamespace(
            action="apply", remote=REMOTE, project_dir=directory, environment=environment,
            confirm=True, json=True, lock_wait=5, plan=False)
        before = len(self.output)
        try:
            hosting_cmd.cmd_host({}, args)
        except SystemExit:
            pass
        printed = [line for line in self.output[before:] if line.startswith("{")]
        for line in reversed(printed):
            payload = json.loads(line)
            if payload.get("project", project) == project:
                return payload
        return {}

    def record(self, project: str, environment: str = ENVIRONMENT):
        return self.repository.load()["hosts"].get(target_key(project, environment))


def checkpoint(state, runtime, kwargs, **fields):
    """One Phase B checkpoint through the scoped repository the apply was given."""
    record = state["hosts"][runtime["key"]]
    record.update(fields)
    kwargs["recovery_repository"]._write(state)


def deliver(validated, runtime, state, kwargs):
    checkpoint(state, runtime, kwargs, loopback_port=runtime["loopback_port"],
               hostnames=sorted(route["hostname"] for route in validated["routes"]),
               compose_project=hosting.compose_project_name(validated))
    if kwargs.get("delivery_holder") is not None:
        kwargs["delivery_holder"]["admission_committed"] = True
    return {"commit": "c" * 40, "derived_environment": {},
            "delivery": {"delivery_succeeded": True}}


class BlockingDelivery:
    """Phase B that stops mid-flight until the test lets it continue."""

    def __init__(self):
        self.in_phase_b = threading.Event()
        self.release = threading.Event()
        self.result = None
        self.error = None

    def __call__(self, validated, runtime, state, kwargs):
        checkpoint(state, runtime, kwargs, build="started")
        self.in_phase_b.set()
        if not self.release.wait(20):
            raise RuntimeError("test never released the blocked apply")
        # A second checkpoint after other targets changed hosts.json.
        checkpoint(state, runtime, kwargs, build="finished")
        return deliver(validated, runtime, state, kwargs)

    def run_in_thread(self, harness: ApplyHarness, directory: str) -> threading.Thread:
        def body():
            try:
                self.result = harness.apply(directory)
            except BaseException as exc:  # noqa: BLE001 -- reported by the test
                self.error = exc
        thread = threading.Thread(target=body, daemon=True)
        thread.start()
        if not self.in_phase_b.wait(20):
            raise AssertionError("the apply never reached Phase B: %r" % (self.error,))
        return thread


class PerTargetPersistTests(unittest.TestCase):
    """(a) Per-target writes never clobber siblings or rewrite unchanged hosts.json."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.repository = RecoveryRepository(self.root / "hosts.json", self.root / "locks")

    def converted_remote(self):
        store = self.repository.partition
        store.mark("conv", layout.CONVERTED)
        for name in ("a", "b"):
            store.write(f"conv/{name}/production", {"generation": 1, "name": name})
        self.repository._write({"version": 1, "hosts": {"legacy/x/production": {"generation": 1}},
                                "coverage_release_pending": {"legacy/x/production": ["z1"]}})
        return store

    def test_unchanged_composed_state_does_not_rewrite_legacy(self):
        self.converted_remote()
        state = self.repository.load()
        legacy = mock.Mock()
        layout.persist(state, self.repository.partition, legacy)
        legacy.assert_not_called()

    def test_plain_mapping_and_missing_document_are_still_written(self):
        legacy = mock.Mock()
        layout.persist({"version": 1, "hosts": {}}, self.repository.partition, legacy)
        legacy.assert_called_once()
        missing = RecoveryRepository(self.root / "fresh" / "hosts.json", self.root / "fresh-locks")
        missing._write(missing.load())
        self.assertTrue((self.root / "fresh" / "hosts.json").exists())

    def test_converted_target_write_touches_only_its_own_file(self):
        store = self.converted_remote()
        before_legacy = (self.root / "hosts.json").read_bytes()
        before_sibling = store.path_for("conv/b/production").read_bytes()
        state = self.repository.load()
        state["hosts"]["conv/a/production"]["generation"] = 2
        legacy = mock.Mock()
        layout.persist(state, store, legacy)
        legacy.assert_not_called()
        self.assertEqual((self.root / "hosts.json").read_bytes(), before_legacy)
        self.assertEqual(store.path_for("conv/b/production").read_bytes(), before_sibling)
        self.assertEqual(store.read("conv/a/production")["generation"], 2)
        # Snapshots move forward: saving the same view again writes nothing.
        with mock.patch.object(store, "write", wraps=store.write) as write:
            layout.persist(state, store, legacy)
        write.assert_not_called()
        legacy.assert_not_called()

    def test_scoped_commit_keeps_newer_sibling_and_top_level_keys(self):
        self.converted_remote()
        key = "legacy/x/production"
        stale = self.repository.load()
        scoped = self.repository.target_scoped(key, stale["hosts"][key])
        # Another writer, after our load: a sibling target and a top-level key change.
        latest = self.repository.load()
        latest["hosts"]["legacy/y/production"] = {"generation": 7}
        latest["coverage_release_pending"] = {"legacy/y/production": ["z9"]}
        self.repository._write(latest)
        stale["hosts"][key]["runtime"] = {"state": "pending"}
        scoped._write(stale)
        on_disk = json.loads((self.root / "hosts.json").read_text())
        self.assertEqual(on_disk["hosts"]["legacy/y/production"], {"generation": 7})
        self.assertEqual(on_disk["coverage_release_pending"], {"legacy/y/production": ["z9"]})
        self.assertEqual(on_disk["hosts"][key]["runtime"], {"state": "pending"})

    def test_scoped_commit_on_converted_target_leaves_legacy_bytes(self):
        store = self.converted_remote()
        key = "conv/a/production"
        state = self.repository.load()
        before_legacy = (self.root / "hosts.json").read_bytes()
        before_sibling = store.path_for("conv/b/production").read_bytes()
        scoped = self.repository.target_scoped(key, state["hosts"][key])
        state["hosts"][key]["runtime"] = {"state": "ready"}
        state["hosts"]["conv/b/production"]["generation"] = 99  # stale-view noise, never written
        scoped._write(state)
        self.assertEqual((self.root / "hosts.json").read_bytes(), before_legacy)
        self.assertEqual(store.path_for("conv/b/production").read_bytes(), before_sibling)
        self.assertEqual(store.read(key)["runtime"], {"state": "ready"})

    def test_scoped_commit_refuses_a_record_changed_by_another_writer(self):
        key = "legacy/x/production"
        self.repository._write({"version": 1, "hosts": {key: {"generation": 1}}})
        state = self.repository.load()
        scoped = self.repository.target_scoped(key, state["hosts"][key])
        other = self.repository.load()
        other["hosts"][key]["generation"] = 2
        self.repository._write(other)
        state["hosts"][key]["runtime"] = {"state": "pending"}
        with self.assertRaisesRegex(ValueError, "generation_conflict"):
            scoped._write(state)
        self.assertEqual(self.repository.load()["hosts"][key], {"generation": 2})


class ApplyReservationTests(unittest.TestCase):
    def setUp(self):
        self.harness = ApplyHarness(self)

    def test_status_explains_an_unconfirmed_first_reservation_without_releasing_it(self):
        args = types.SimpleNamespace(action="status", remote=REMOTE, json=True,
                                     environment=ENVIRONMENT,
                                     project_dir=self.harness.target("alpha", "a.example.test"))
        reservation = new_reservation(None, operation_id="apply-a", loopback_port=18700,
                                      hostnames=["a.example.test"], machine_identity=MACHINE)
        state = {"version": 1, "hosts": {target_key("alpha"): {RESERVATION_FIELD: reservation}}}
        self.harness.repository._write(state)
        with mock.patch.object(hosting_cmd, "_host_runtime_status") as status:
            for revision in (None, "a" * 40):
                status.return_value = {"generation": 0, "deployed_revision": revision}
                hosting_cmd._cmd_host({}, args)
                pending = json.loads(self.harness.output[-1])["apply_reservation"]
                self.assertEqual(pending["held_ports"], [18700])
                self.assertEqual("guidance" in pending, revision is None)
                self.assertEqual("next_command" in pending, revision is None)
            args.name = "demo"
            status.return_value = {"generation": 0}
            with mock.patch("sandbox.hosting.target_resolution.resolve", return_value=args):
                hosting_cmd._cmd_host({}, args)
            pending = json.loads(self.harness.output[-1])["apply_reservation"]
            self.assertEqual(pending["next_command"], "sb host stack list --remote r1 --json")
        self.assertEqual(self.harness.record("alpha")[RESERVATION_FIELD], reservation)

    def test_success_commits_port_and_drops_reservation(self):
        directory = self.harness.target("alpha", "alpha.example.test")
        payload = self.harness.apply(directory)
        self.assertTrue(payload.get("ok"), payload)
        record = self.harness.record("alpha")
        self.assertEqual(record["loopback_port"], first_choice_port("alpha"))
        self.assertNotIn(RESERVATION_FIELD, record)

    def test_phase_b_runs_without_the_global_state_lock(self):
        directory = self.harness.target("alpha", "alpha.example.test")
        blocked = BlockingDelivery()
        self.harness.effects["alpha"] = blocked
        thread = blocked.run_in_thread(self.harness, directory)
        try:
            started = time.monotonic()
            with self.harness.repository.state_lock(timeout_seconds=2):
                pass
            self.assertLess(time.monotonic() - started, 2)
            reservation = pending_reservation(self.harness.record("alpha"))
            self.assertEqual(reservation["loopback_port"], first_choice_port("alpha"))
            self.assertEqual(reservation["hostnames"], ["alpha.example.test"])
            self.assertTrue(reservation["operation_id"].startswith("apply-"))
        finally:
            blocked.release.set()
            thread.join(20)
        self.assertIsNone(blocked.error)
        self.assertTrue(blocked.result.get("ok"), blocked.result)
        self.assertEqual(self.harness.record("alpha")["build"], "finished")

    def test_concurrent_applies_never_share_a_port_or_hostname(self):
        """(b) A second target's Phase A sees the first target's reservation."""
        first = self.harness.target("alpha", "alpha.example.test")
        rival = colliding_project("alpha")
        second = self.harness.target(rival, f"{rival}.example.test")
        blocked = BlockingDelivery()
        self.harness.effects["alpha"] = blocked
        thread = blocked.run_in_thread(self.harness, first)
        try:
            reserved = pending_reservation(self.harness.record("alpha"))["loopback_port"]
            self.assertEqual(first_choice_port(rival), reserved)
            payload = self.harness.apply(second)
            self.assertTrue(payload.get("ok"), payload)
            self.assertNotEqual(self.harness.record(rival)["loopback_port"], reserved)
            # The same name from another project, and from another environment of
            # the same project, is refused while the first apply is in flight.
            taken = self.harness.target("gamma", "alpha.example.test")
            refused = self.harness.apply(taken)
            self.assertEqual(refused.get("code"), "hostname_owned_by_other_project", refused)
            self.assertIsNone(self.harness.record("gamma"))
            sibling = self.harness.target("alpha", "alpha.example.test", environment="staging")
            refused = self.harness.apply(sibling)
            self.assertEqual(refused.get("code"), "hostname_reserved", refused)
            self.assertIsNone(self.harness.record("alpha", "staging"))
        finally:
            blocked.release.set()
            thread.join(20)
        self.assertIsNone(blocked.error)
        self.assertTrue(blocked.result.get("ok"), blocked.result)
        self.assertEqual(self.harness.record("alpha")["loopback_port"], reserved)

    def test_two_phase_a_threads_allocate_distinct_ports(self):
        """Phase A itself is serialized: racing reservations never share a port."""
        repository = self.harness.repository
        projects = ["alpha", colliding_project("alpha")]
        barrier = threading.Barrier(len(projects))
        ports, errors = {}, []

        def reserve(project):
            try:
                barrier.wait(5)
                key = target_key(project)
                with repository.state_lock(timeout_seconds=5):
                    state = repository.load()
                    view = repository_module.reservation_view(state, key)
                    port = hosting.allocate_loopback_port(view, key)
                    state["hosts"].setdefault(key, {})[RESERVATION_FIELD] = \
                        repository_module.new_reservation(
                            state["hosts"].get(key), operation_id="apply-" + project,
                            loopback_port=port, hostnames=[f"{project}.example.test"],
                            machine_identity=MACHINE)
                    time.sleep(0.05)
                    repository._write(state)
                ports[project] = port
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=reserve, args=(name,)) for name in projects]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        self.assertEqual(errors, [])
        self.assertEqual(len(set(ports.values())), 2, ports)
        state = repository.load()
        self.assertEqual({pending_reservation(state["hosts"][target_key(name)])["loopback_port"]
                          for name in projects}, set(ports.values()))

    def test_destroy_of_one_target_finishes_while_another_apply_is_in_phase_b(self):
        """(c) host destroy on A does not wait behind B's in-flight effects."""
        repository = self.harness.repository
        repository._write({"version": 1, "hosts": {target_key("alpha"): {
            "compose_project": "sandbox-host-alpha-production", "loopback_port": 18500,
            "hostnames": ["alpha.example.test"], "generation": 1}}})
        directory = self.harness.target("beta", "beta.example.test")
        blocked = BlockingDelivery()
        self.harness.effects["beta"] = blocked
        found = {"found": True, "fences": [], "compose_project": "sandbox-host-alpha-production",
                 "front_door": "nginx", "remote": {"route": 0}, "other_environments": [],
                 "origin_certificate": None, "state_entry": True}
        with mock.patch.object(destroy, "plan", side_effect=lambda *_a, **_k: dict(found)), \
                mock.patch.object(destroy, "_remove_edge"), \
                mock.patch.object(destroy, "_target_lease",
                                  side_effect=lambda *_a, **_k: contextlib.nullcontext()), \
                mock.patch.object(destroy, "_other_lifetime_source_owner", return_value=False), \
                mock.patch.object(destroy.remote, "resolve_sandbox_home", return_value="/home/u/sandbox"), \
                mock.patch.object(destroy.remote, "ssh_run", return_value=subprocess.CompletedProcess(
                    [], 0, "removed\nsource=removed\n", "")):
            # Control: a holder of the global state lock does stall destroy.
            with repository.state_lock(timeout_seconds=2):
                with self.assertRaises(destroy.DestroyError) as stalled:
                    destroy.execute(ENTRY, REMOTE, "alpha", ENVIRONMENT, lock_wait=0.5)
            self.assertEqual(stalled.exception.code, "host_lock_busy")
            thread = blocked.run_in_thread(self.harness, directory)
            try:
                started = time.monotonic()
                result = destroy.execute(ENTRY, REMOTE, "alpha", ENVIRONMENT, lock_wait=5)
                elapsed = time.monotonic() - started
            finally:
                blocked.release.set()
                thread.join(20)
        self.assertEqual(result["state"], "destroyed")
        self.assertLess(elapsed, 5)
        self.assertIsNone(blocked.error)
        self.assertTrue(blocked.result.get("ok"), blocked.result)
        hosts = repository.load()["hosts"]
        self.assertNotIn(target_key("alpha"), hosts)
        self.assertEqual(hosts[target_key("beta")]["build"], "finished")
        self.assertNotIn(RESERVATION_FIELD, hosts[target_key("beta")])

    def test_crash_in_phase_b_leaves_a_fenced_visible_reservation(self):
        """(d) An interrupted apply keeps its claim for spec 054 recovery."""
        directory = self.harness.target("alpha", "alpha.example.test")

        def crash(validated, runtime, state, kwargs):
            checkpoint(state, runtime, kwargs, hosting_operation={
                "request_id": "req-alpha", "phase": "admitted"})
            kwargs["delivery_holder"]["admission_committed"] = True
            raise KeyboardInterrupt("controller killed mid-apply")

        self.harness.effects["alpha"] = crash
        with self.assertRaises(KeyboardInterrupt):
            self.harness.apply(directory)
        record = self.harness.record("alpha")
        reservation = pending_reservation(record)
        self.assertIsNotNone(reservation)
        self.assertEqual(reservation["loopback_port"], first_choice_port("alpha"))
        self.assertEqual(reservation["hostnames"], ["alpha.example.test"])
        self.assertEqual(record["hosting_operation"]["request_id"], "req-alpha")
        # Nothing frees it without authoritative proof.
        self.assertEqual(self.harness.repository.finish_reservation(
            target_key("alpha"), reservation, succeeded=False,
            proof={"admission": "refused", "effects_started": False}), "kept")
        # Other targets still cannot take its port or names.
        rival = colliding_project("alpha")
        payload = self.harness.apply(self.harness.target(rival, f"{rival}.example.test"))
        self.assertTrue(payload.get("ok"), payload)
        self.assertNotEqual(self.harness.record(rival)["loopback_port"], reservation["loopback_port"])
        refused = self.harness.apply(self.harness.target("gamma", "alpha.example.test"))
        self.assertEqual(refused.get("code"), "hostname_owned_by_other_project", refused)
        self.assertEqual(pending_reservation(self.harness.record("alpha")), reservation)

    def test_destroy_keeps_dns_rows_named_by_another_targets_reservation(self):
        state = {"version": 1, "hosts": {
            target_key("beta"): {RESERVATION_FIELD: repository_module.new_reservation(
                None, operation_id="apply-beta", loopback_port=18600,
                hostnames=["shared.example.test"], machine_identity=MACHINE)}}}
        self.assertEqual(destroy._names_reserved_elsewhere(state, target_key("alpha")),
                         {"shared.example.test"})
        row = {"zone_id": "z1", "created_id": "rec1", "applied": {"name": "Shared.Example.Test."}}
        self.assertTrue(destroy._reserved_row(row, {"shared.example.test"}))
        self.assertFalse(destroy._reserved_row(row, set()))


def crash_after_source_publish(validated, runtime, state, kwargs):
    """Apply A dies after admission and source publish, before its runtime record."""
    checkpoint(state, runtime, kwargs, hosting_operation={
        "request_id": "req-" + validated["project"], "phase": "source_publish"})
    kwargs["delivery_holder"]["admission_committed"] = True
    raise KeyboardInterrupt("controller killed after source_publish")


class PredecessorReservationTests(unittest.TestCase):
    """Sol P0 #1: a refused retry never frees an unresolved predecessor's claim."""

    def setUp(self):
        self.harness = ApplyHarness(self)
        self.directory = self.harness.target("alpha", "alpha.example.test")

    def test_refused_retry_restores_the_crashed_predecessors_reservation(self):
        self.harness.effects["alpha"] = crash_after_source_publish
        with self.assertRaises(KeyboardInterrupt):
            self.harness.apply(self.directory)
        crashed = pending_reservation(self.harness.record("alpha"))
        self.assertIsNotNone(crashed)
        self.assertNotIn("loopback_port", self.harness.record("alpha"))
        seen = {}

        def predecessor_unresolved(validated, runtime, state, kwargs):
            # Retry B: its Phase A replaced the field; the predecessor check refuses
            # before admission, with an attempt that holds nothing.
            seen["during"] = pending_reservation(self.harness.record("alpha"))
            kwargs["delivery_holder"]["attempt"] = FakeAttempt()
            raise hosting.HostingError("predecessor_unresolved")

        self.harness.effects["alpha"] = predecessor_unresolved
        refused = self.harness.apply(self.directory)
        self.assertFalse(refused.get("ok"), refused)
        self.assertNotEqual(seen["during"]["operation_id"], crashed["operation_id"])
        self.assertEqual([item["operation_id"] for item in superseded_reservations(seen["during"])],
                         [crashed["operation_id"]])
        # B's pre-admission release put A's reservation back; A's port stays held.
        self.assertEqual(pending_reservation(self.harness.record("alpha")), crashed)
        rival = colliding_project("alpha")
        payload = self.harness.apply(self.harness.target(rival, f"{rival}.example.test"))
        self.assertTrue(payload.get("ok"), payload)
        self.assertNotEqual(self.harness.record(rival)["loopback_port"], crashed["loopback_port"])
        taken = self.harness.apply(self.harness.target("gamma", "alpha.example.test"))
        self.assertFalse(taken.get("ok"), taken)
        # A successful apply of the target settles the predecessor and drops the chain.
        del self.harness.effects["alpha"]
        settled = self.harness.apply(self.directory)
        self.assertTrue(settled.get("ok"), settled)
        self.assertNotIn(RESERVATION_FIELD, self.harness.record("alpha"))

    def test_reservation_view_and_hostnames_count_superseded_claims(self):
        older = new_reservation(None, operation_id="apply-a", loopback_port=18700,
                                hostnames=["a.example.test"], machine_identity=MACHINE)
        newer = new_reservation({RESERVATION_FIELD: older}, operation_id="apply-b",
                                loopback_port=18701, hostnames=["b.example.test"],
                                machine_identity=MACHINE)
        state = {"version": 1, "hosts": {target_key("alpha"): {RESERVATION_FIELD: newer}}}
        view = repository_module.reservation_view(state, target_key("beta"))
        ports = {record.get("loopback_port") for record in view["hosts"].values()}
        self.assertTrue({18700, 18701} <= ports)
        self.assertEqual(repository_module.in_flight_hostname_owner(
            state, target_key("beta"), ["A.Example.Test."]), target_key("alpha"))
        self.assertEqual(destroy._names_reserved_elsewhere(state, target_key("beta")),
                         {"a.example.test", "b.example.test"})


class FakeZoneClient:
    def __init__(self, mode):
        self.mode = mode
        self.changes = []

    def current_ssl_mode(self, _zone_id):
        return self.mode

    def ssl_mode(self, _zone_id, mode):
        self.changes.append(mode)
        self.mode = mode


class ZoneSslLockTests(unittest.TestCase):
    """Sol P0 #2: a rollback never downgrades a zone another target now needs."""

    ZONE = {"id": "zone-1", "name": "example.com"}

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.repository = RecoveryRepository(root / "hosts.json", root / "locks")

    def reserve(self, project, hostname):
        return {RESERVATION_FIELD: new_reservation(
            None, operation_id="apply-" + project, loopback_port=first_choice_port(project),
            hostnames=[hostname], machine_identity=MACHINE)}

    def test_rollback_keeps_strict_while_another_target_in_the_zone_applies(self):
        self.repository._write({"version": 1, "hosts": {
            target_key("alpha"): self.reserve("alpha", "a.example.com"),
            target_key("beta"): self.reserve("beta", "b.example.com"),
            target_key("other"): self.reserve("other", "c.example.org")}})
        client = FakeZoneClient("full")
        changed_a, names_a = {}, {}
        hosting_cmd._ensure_zone_strict(client, self.repository, self.ZONE, True, changed_a, names_a)
        self.assertEqual(changed_a, {"zone-1": "full"})
        # B (another target, same zone) sees strict and changes nothing.
        changed_b = {}
        hosting_cmd._ensure_zone_strict(client, self.repository, self.ZONE, True, changed_b, {})
        self.assertEqual(changed_b, {})
        # A fails: B's reservation in the zone keeps it strict.
        notes = []
        failures = hosting_cmd._restore_zone_ssl_modes(
            client, self.repository, target_key("alpha"), changed_a, names_a, notes.append)
        self.assertEqual(failures, [])
        self.assertEqual(client.mode, "strict")
        self.assertEqual(client.changes, ["strict"])
        self.assertIn("kept zone example.com strict", notes[0])
        # With B delivered (saved hostnames, no reservation) it still stays strict.
        state = self.repository.load()
        state["hosts"][target_key("beta")] = {"hostnames": ["b.example.com"], "loopback_port": 18800}
        self.repository._write(state)
        hosting_cmd._restore_zone_ssl_modes(
            client, self.repository, target_key("alpha"), changed_a, names_a)
        self.assertEqual(client.mode, "strict")
        # Nobody else in the zone (a target in another zone does not count): restored.
        state = self.repository.load()
        del state["hosts"][target_key("beta")]
        self.repository._write(state)
        self.assertEqual(hosting_cmd._restore_zone_ssl_modes(
            client, self.repository, target_key("alpha"), changed_a, names_a), [])
        self.assertEqual(client.mode, "full")

    def test_rollback_keeps_strict_while_a_sibling_partition_is_unreadable(self):
        """An unreadable target file may hold a name in the zone: never restore ``full``."""
        store = self.repository.partition
        store.mark(REMOTE, layout.CONVERTED)
        store.write(target_key("alpha"), self.reserve("alpha", "a.example.com"))
        store.path_for(target_key("beta")).write_text("{not json")
        client = FakeZoneClient("full")
        changed, names = {}, {}
        hosting_cmd._ensure_zone_strict(client, self.repository, self.ZONE, True, changed, names)
        self.assertEqual(changed, {"zone-1": "full"})
        self.assertEqual(self.repository.zone_strict_dependents("example.com", target_key("alpha")),
                         [repository_module.UNREADABLE_DEPENDENT])
        notes = []
        self.assertEqual(hosting_cmd._restore_zone_ssl_modes(
            client, self.repository, target_key("alpha"), changed, names, notes.append), [])
        self.assertEqual(client.mode, "strict")
        self.assertIn("kept zone example.com strict", notes[0])
        # The target's own unreadable file is not another dependent; once the
        # sibling is readable again (and outside the zone) the mode is restored.
        store.write(target_key("beta"), {"hostnames": ["b.example.org"]})
        self.assertEqual(self.repository.zone_strict_dependents("example.com", target_key("alpha")), [])
        self.assertEqual(hosting_cmd._restore_zone_ssl_modes(
            client, self.repository, target_key("alpha"), changed, names), [])
        self.assertEqual(client.mode, "full")

    def test_zone_ssl_read_and_change_wait_for_the_zone_lock(self):
        client = FakeZoneClient("full")
        held, release = threading.Event(), threading.Event()

        def rollback_in_progress():
            with self.repository.zone_ssl_lock("zone-1"):
                held.set()
                release.wait(10)

        thread = threading.Thread(target=rollback_in_progress, daemon=True)
        thread.start()
        self.assertTrue(held.wait(5))
        try:
            with mock.patch.object(hosting_cmd, "_ZONE_SSL_LOCK_WAIT_SECONDS", 0.2):
                with self.assertRaisesRegex(TimeoutError, "operation_busy"):
                    hosting_cmd._ensure_zone_strict(client, self.repository, self.ZONE, True, {}, {})
                self.assertEqual(client.changes, [])
                # Another zone is not serialized behind it.
                hosting_cmd._ensure_zone_strict(
                    client, self.repository, {"id": "zone-2", "name": "example.org"}, True, {}, {})
                self.assertEqual(client.changes, ["strict"])
        finally:
            release.set()
            thread.join(5)
        # The zone lock is free again, and it is never taken under state.lock.
        with self.repository.zone_ssl_lock("zone-1", timeout_seconds=1):
            with self.repository.state_lock(timeout_seconds=1):
                pass


def state_lock_is_free(repository) -> bool:
    """True when no other holder has the state lock (flock is per open file)."""
    try:
        with repository.state_lock(timeout_seconds=0.1):
            return True
    except TimeoutError:
        return False


class LockOrderTests(unittest.TestCase):
    """Sol P1: state.lock is innermost; never held while taking registration or broker locks."""

    def test_apply_takes_the_registration_lock_without_the_state_lock(self):
        harness = ApplyHarness(self)
        directory = harness.target("alpha", "alpha.example.test")
        observed = []

        @contextlib.contextmanager
        def registration(*_args, **_kwargs):
            observed.append(state_lock_is_free(harness.repository))
            yield

        with mock.patch.object(hosting_cmd.remote, "registered_remote_lock", side_effect=registration):
            payload = harness.apply(directory)
        self.assertTrue(payload.get("ok"), payload)
        self.assertEqual(observed, [True])

    def test_recovery_takes_authority_and_broker_without_the_state_lock(self):
        fixture = _recovery_tests.HostRecoveryServiceTests("test_exact_reconcile_advances_once_and_replay_observes_nothing")
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        observed = []

        @contextlib.contextmanager
        def guard(name):
            observed.append((name, state_lock_is_free(fixture.repository)))
            yield

        service = _recovery_tests.RecoveryService(
            repository=fixture.repository, job_lookup=lambda _job: fixture.job(),
            source_check=lambda _operation: True, observer=fixture.observation,
            authority_guard=lambda _request, _operation: guard("authority"),
            broker_guard=lambda _request: guard("broker"))
        result = service.recover(fixture.request)
        self.assertTrue(result["ok"], result)
        self.assertEqual(observed, [("authority", True), ("broker", True)])
        self.assertEqual(fixture.repository.load()["hosts"][fixture.target.key]["generation"], 1)

    def test_recovery_rechecks_an_operation_changed_while_unlocked(self):
        fixture = _recovery_tests.HostRecoveryServiceTests("test_exact_reconcile_advances_once_and_replay_observes_nothing")
        fixture.setUp()
        self.addCleanup(fixture.tearDown)

        @contextlib.contextmanager
        def authority(_request, _operation):
            # A state-lock-only writer lands between the pre-check and the commit.
            state = fixture.repository.load()
            state["hosts"][fixture.target.key]["hosting_operation"]["request_id"] = "apply-2"
            fixture.repository._write(state)
            yield

        service = _recovery_tests.RecoveryService(
            repository=fixture.repository, job_lookup=lambda _job: fixture.job(),
            source_check=lambda _operation: True, observer=fixture.observation,
            authority_guard=authority)
        result = service.recover(fixture.request)
        self.assertFalse(result["ok"], result)
        self.assertEqual(fixture.calls, [])


class DestroyReservationRecheckTests(unittest.TestCase):
    """Sol P1: destroy decides reserved DNS rows only under its final locked read."""

    ROW = {"zone_id": "z1", "created_id": "rec1", "previous": None,
           "applied": {"name": "shared.example.test", "type": "A", "content": "192.0.2.10"}}

    def setUp(self):
        self.harness = ApplyHarness(self)
        self.repository = self.harness.repository
        self.repository._write({"version": 1, "hosts": {
            target_key("alpha"): {"compose_project": "sandbox-host-alpha-production",
                                  "loopback_port": 18500, "hostnames": ["shared.example.test"],
                                  "records": [dict(self.ROW)], "generation": 1},
            target_key("beta"): {RESERVATION_FIELD: new_reservation(
                None, operation_id="apply-beta", loopback_port=18600,
                hostnames=["shared.example.test"], machine_identity=MACHINE)}}})
        self.client = mock.Mock()
        self.client.record.return_value = dict(self.ROW["applied"])

    def destroy_alpha(self, during_teardown):
        found = {"found": True, "fences": [], "compose_project": "sandbox-host-alpha-production",
                 "front_door": "nginx", "remote": {"route": 0}, "other_environments": [],
                 "origin_certificate": None, "state_entry": True}

        def teardown(*_args, **_kwargs):
            during_teardown()
            return subprocess.CompletedProcess([], 0, "removed\nsource=removed\n", "")

        with mock.patch.object(destroy, "plan", side_effect=lambda *_a, **_k: dict(found)), \
                mock.patch.object(destroy, "_remove_edge"), \
                mock.patch.object(destroy, "_target_lease",
                                  side_effect=lambda *_a, **_k: contextlib.nullcontext()), \
                mock.patch.object(destroy, "_other_lifetime_source_owner", return_value=False), \
                mock.patch.object(destroy.remote, "resolve_sandbox_home", return_value="/home/u/sandbox"), \
                mock.patch.object(destroy.remote, "ssh_run", side_effect=teardown):
            return destroy.execute(ENTRY, REMOTE, "alpha", ENVIRONMENT, lock_wait=5,
                                   client_factory=lambda: self.client)

    def test_row_released_by_a_refused_apply_is_cleaned_up(self):
        def beta_refused_before_admission():
            reservation = pending_reservation(self.repository.load()["hosts"][target_key("beta")])
            self.assertEqual(self.repository.finish_reservation(
                target_key("beta"), reservation, succeeded=False,
                proof={"admission": "refused", "effects_started": False}), "released")

        result = self.destroy_alpha(beta_refused_before_admission)
        self.assertEqual(result["state"], "destroyed")
        self.client.restore_record.assert_called_once_with("z1", None, "rec1")
        self.assertEqual(result["cloudflare"], [{"zone_id": "z1", "state": "removed"}])
        self.assertNotIn(target_key("alpha"), self.repository.load()["hosts"])

    def test_row_still_reserved_is_kept_with_its_holder(self):
        result = self.destroy_alpha(lambda: None)
        self.client.restore_record.assert_not_called()
        self.assertEqual(result["cloudflare"], [{"zone_id": "z1", "state": "kept_shared",
                                                 "record_id": "rec1",
                                                 "reserved_by": target_key("beta")}])

    def run_destroy(self, project, *, found=True, during_teardown=None):
        """``host destroy`` of ``project`` with the remote and edge replaced."""
        def plan(_state, _entry, _remote, name, _environment, **_kwargs):
            return {"found": found, "fences": [], "front_door": "nginx",
                    "compose_project": f"sandbox-host-{name}-production",
                    "remote": {"route": 0}, "other_environments": [],
                    "origin_certificate": None, "state_entry": found}

        def teardown(*_args, **_kwargs):
            if during_teardown is not None:
                during_teardown()
            return subprocess.CompletedProcess([], 0, "removed\nsource=removed\n", "")

        with mock.patch.object(destroy, "plan", side_effect=plan), \
                mock.patch.object(destroy, "_remove_edge"), \
                mock.patch.object(destroy, "_target_lease",
                                  side_effect=lambda *_a, **_k: contextlib.nullcontext()), \
                mock.patch.object(destroy, "_other_lifetime_source_owner", return_value=False), \
                mock.patch.object(destroy.remote, "resolve_sandbox_home", return_value="/home/u/sandbox"), \
                mock.patch.object(destroy.remote, "ssh_run", side_effect=teardown):
            return destroy.execute(ENTRY, REMOTE, project, ENVIRONMENT, lock_wait=5,
                                   client_factory=lambda: self.client)

    def test_concurrent_destroys_of_a_shared_row_leave_one_cleanup(self):
        """Sol P1 (a): the first read keeps a row another target saved as a candidate."""
        state = self.repository.load()
        state["hosts"][target_key("beta")] = {
            "compose_project": "sandbox-host-beta-production", "loopback_port": 18600,
            "hostnames": ["shared.example.test"], "records": [dict(self.ROW)], "generation": 1}
        self.repository._write(state)
        nested = {}

        def beta_destroyed_meanwhile():
            # B's whole destroy runs while A tears down: A still holds the row.
            nested["beta"] = self.run_destroy("beta")

        result = self.run_destroy("alpha", during_teardown=beta_destroyed_meanwhile)
        self.assertEqual(nested["beta"]["cloudflare"], [{"zone_id": "z1", "state": "kept_shared",
                                                        "record_id": "rec1"}])
        # A's final locked read no longer sees B: the last owner removes the row.
        self.client.restore_record.assert_called_once_with("z1", None, "rec1")
        self.assertEqual(result["cloudflare"], [{"zone_id": "z1", "state": "removed"}])
        final = self.repository.load()
        self.assertEqual(final["hosts"], {})
        self.assertNotIn(destroy.DNS_CLEANUP_FIELD, final)

    def test_row_kept_only_for_a_reservation_keeps_durable_cleanup_evidence(self):
        """Sol P1 (b): a row kept for another target's pending apply is never lost."""
        result = self.run_destroy("alpha")
        self.assertEqual(result["cloudflare"][0]["reserved_by"], target_key("beta"))
        state = self.repository.load()
        self.assertNotIn(target_key("alpha"), state["hosts"])
        self.assertEqual(state[destroy.DNS_CLEANUP_FIELD], {target_key("alpha"): [self.ROW]})
        # A re-run while the reservation still holds the name keeps the evidence.
        again = self.run_destroy("alpha", found=False)
        self.assertEqual(again["state"], "absent")
        self.assertEqual(again["cloudflare"][0]["reserved_by"], target_key("beta"))
        self.client.restore_record.assert_not_called()
        self.assertIn(target_key("alpha"), self.repository.load()[destroy.DNS_CLEANUP_FIELD])
        # The competing apply is refused and drops its reservation: the evidence
        # lets the next destroy run remove the row.
        reservation = pending_reservation(self.repository.load()["hosts"][target_key("beta")])
        self.assertEqual(self.repository.finish_reservation(
            target_key("beta"), reservation, succeeded=False,
            proof={"admission": "refused", "effects_started": False}), "released")
        settled = self.run_destroy("alpha", found=False)
        self.client.restore_record.assert_called_once_with("z1", None, "rec1")
        self.assertEqual(settled["cloudflare"], [{"zone_id": "z1", "state": "removed"}])
        self.assertNotIn(destroy.DNS_CLEANUP_FIELD, self.repository.load())

    def test_a_row_saved_by_another_target_is_not_retained_as_evidence(self):
        state = self.repository.load()
        state["hosts"][target_key("beta")] = {"records": [dict(self.ROW)], "generation": 1}
        self.repository._write(state)
        result = self.run_destroy("alpha")
        self.assertEqual(result["cloudflare"], [{"zone_id": "z1", "state": "kept_shared",
                                                 "record_id": "rec1"}])
        self.assertNotIn(destroy.DNS_CLEANUP_FIELD, self.repository.load())

    def test_converted_persist_writes_legacy_cleanup_pending_before_deleting_partition(self):
        from sandbox.hosting.state_partition import layout
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            legacy_path = root / "hosts.json"
            part_store = layout.PartitionStore(root / "targets")
            part_store.mark("r1", "converted")
            part_store.write("r1/alpha/production", {"compose_project": "p1", "records": [dict(self.ROW)]})
            legacy_path.write_text(json.dumps({"version": 1, "hosts": {}}))
            state = layout.compose({"version": 1, "hosts": {}}, part_store)
            state["hosts"].pop("r1/alpha/production", None)
            state[destroy.DNS_CLEANUP_FIELD] = {"r1/alpha/production": [dict(self.ROW)]}
            order = []

            def write_legacy(doc):
                order.append(("write_legacy", destroy.DNS_CLEANUP_FIELD in doc))
                legacy_path.write_text(json.dumps(doc))

            orig_delete = part_store.delete

            def tracked_delete(k):
                order.append(("delete_partition", k))
                return orig_delete(k)

            with mock.patch.object(part_store, "delete", side_effect=tracked_delete):
                layout.persist(state, part_store, write_legacy)
            self.assertEqual(order, [
                ("write_legacy", True),
                ("delete_partition", "r1/alpha/production"),
            ])

    def test_reservation_view_includes_pinned_stack_ports(self):
        from sandbox.hosting.recovery.repository import reservation_view
        fake_stacks = {
            "stacks": {
                "r1/demo": {
                    "remote": "r1",
                    "project": "demo",
                    "environment": "sandbox",
                    "ports": {"app": 18421, "mailpit": 18422},
                }
            }
        }
        with mock.patch("sandbox.hosting.stack_registry.read", return_value=fake_stacks):
            view = reservation_view({"version": 1, "hosts": {}}, target_key("other"))
        ports = {rec.get("loopback_port") for rec in view["hosts"].values() if isinstance(rec, dict)}
        self.assertTrue({18421, 18422}.issubset(ports))


if __name__ == "__main__":
    unittest.main()
