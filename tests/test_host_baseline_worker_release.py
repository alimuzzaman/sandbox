"""Focused regressions for installed worker authority and gate evidence."""
from __future__ import annotations

from contextlib import contextmanager
import copy
import io
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from sandbox.config.hosting_local import LocalHostingPolicy
from sandbox.hosting.baselines import BaselineError, worker_entry
from sandbox.hosting.baselines.gate import BaselineGate
from sandbox.hosting.baselines.release import (
    WORKER_CAPABILITY,
    WORKER_EXTENSION,
    VerifiedWorkerRelease,
    WorkerDescriptor,
)
from sandbox.hosting.endpoints.models import OwnerLocal


class MemoryGateRepository:
    def __init__(self):
        self.target = SimpleNamespace(key="project/dev")
        self.incarnation = "i-" + "a" * 32
        self.document = None

    @contextmanager
    def writer(self):
        yield

    def read_authority(self):
        return copy.deepcopy(self.document)

    def commit_authority(self, document):
        self.document = copy.deepcopy(document)


class GateEvidenceTests(unittest.TestCase):
    def test_request_grammar_matches_binding_and_gate_admission_inspection(self):
        from dataclasses import replace
        from sandbox.hosting.endpoints.authority import CanonicalTarget, TargetOwnership
        from sandbox.hosting.baselines.held_writer import HeldWriterBinding
        from sandbox.hosting.baselines.models import validate_request_id
        binding = HeldWriterBinding('a' * 32, 'b' * 32, 'c' * 24, 'd' * 64,
            'e' * 64, 'i-' + 'f' * 32, 'request', 'operation', '0' * 64)
        accepted = 'r:' + 'a' * 62
        self.assertEqual(validate_request_id(accepted), accepted)
        self.assertEqual(replace(binding, request_id=accepted).request_id, accepted)
        run = Mock(return_value=SimpleNamespace(returncode=0, stdout=''))
        ownership = TargetOwnership.acquire(CanonicalTarget('a' * 24, os.geteuid(),
            Path('/synthetic-host'), 'project', 'fixture'), accepted, run=run, assert_fence=Mock())
        ownership.require()
        self.assertEqual(ownership.request_id, accepted)
        repository, gate = self.released_gate()
        try:
            token = gate.claim_writer('apply', accepted)
            gate.quiesce(token)
            gate.finish(token, success=True)
            self.assertEqual(gate.inspect(accepted)['request_id'], accepted)
            self.assertEqual(gate.inspect_exec(accepted)['request_id'], accepted)
            for invalid in (accepted + 'x', ':start', 'a/b', 'a b', 'a+b', 'a\n'):
                with self.subTest(invalid=invalid):
                    for validate in (validate_request_id, gate.inspect, gate.inspect_exec,
                                     lambda value: replace(binding, request_id=value),
                                     lambda value: gate.claim_writer('apply', value)):
                        with self.assertRaises(BaselineError):
                            validate(invalid)
                    from sandbox.hosting.endpoints.models import EndpointRefusal
                    with self.assertRaises(EndpointRefusal):
                        TargetOwnership.acquire(ownership.target, invalid, run=run, assert_fence=Mock())
        finally:
            gate.__exit__(None, None, None)

    def released_gate(self):
        repository = MemoryGateRepository()
        gate = BaselineGate(repository)
        gate.__enter__()
        initial = gate.claim_writer("apply", "initial-apply")
        gate.quiesce(initial)
        gate.finish(initial, success=True)
        return repository, gate

    def test_worker_requires_pid_zero_and_unresolved_worker_cannot_release(self):
        _repository, gate = self.released_gate()
        try:
            worker_id = "e" * 64
            token = gate.claim_writer("apply", "worker-run")
            gate.quiesce(token)
            gate.track_worker(token, worker_id)
            gate.dispatch_worker(token, worker_id,
                                 start=lambda identity, acknowledge: acknowledge(identity))

            with self.assertRaises(BaselineError):
                gate.inspect_worker_terminal(token, worker_id, inspect=lambda identity: {
                    "ID": identity, "Running": False, "ExitCode": 0, "Pid": 7})
            with self.assertRaises(BaselineError):
                gate.finish(token, success=True)
            self.assertTrue(gate.safety()["fenced"])
        finally:
            gate.__exit__(None, None, None)

    def test_worker_pid_zero_is_terminal_and_independent_exec_needs_no_pid(self):
        _repository, gate = self.released_gate()
        try:
            worker_id = "f" * 64
            token = gate.claim_writer("apply", "worker-complete")
            gate.quiesce(token)
            gate.track_worker(token, worker_id)
            gate.dispatch_worker(token, worker_id,
                                 start=lambda identity, acknowledge: acknowledge(identity))
            observation = gate.inspect_worker_terminal(token, worker_id, inspect=lambda identity: {
                "ID": identity, "Running": False, "ExitCode": 0, "Pid": 0})
            self.assertEqual(observation["Pid"], 0)
            gate.finish(token, success=True)
            self.assertFalse(gate.safety()["fenced"])
        finally:
            gate.__exit__(None, None, None)

        _repository, gate = self.released_gate()
        try:
            exec_id = "d" * 64
            token = gate.claim_writer("exec", "independent-exec")
            gate.quiesce(token)
            gate.track_exec(token, exec_id)
            gate.dispatch_exec(token, exec_id,
                               start=lambda identity, acknowledge: acknowledge(identity))
            gate.inspect_exec_terminal(token, exec_id, inspect=lambda identity: {
                "ID": identity, "Running": False, "ExitCode": 0})
            gate.finish(token, success=True)
            self.assertTrue(gate.inspect_exec("independent-exec")["ok"])
        finally:
            gate.__exit__(None, None, None)

    def test_exec_inspection_is_read_only_for_missing_failed_and_restarted_results(self):
        repository, gate = self.released_gate()
        try:
            before = gate.safety()
            missing = gate.inspect_exec("not-started")
            self.assertEqual((missing["state"], missing["cessation"], missing["ok"]),
                             ("missing", "unknown", False))
            self.assertEqual(gate.safety(), before)

            token = gate.claim_writer("exec", "failed-exec")
            gate.quiesce(token)
            gate.track_exec(token, "c" * 64)
            gate.finish(token, success=False, code="exec_failed")
            failed = gate.inspect_exec("failed-exec")
            self.assertEqual((failed["state"], failed["cessation"], failed["ok"]),
                             ("failed", "unknown", False))
            self.assertTrue(failed["fenced"])
        finally:
            gate.__exit__(None, None, None)

        repository, gate = self.released_gate()
        try:
            token = gate.claim_writer("exec", "completed-exec")
            gate.quiesce(token)
            exec_id = "b" * 64
            gate.track_exec(token, exec_id)
            gate.dispatch_exec(token, exec_id,
                               start=lambda identity, acknowledge: acknowledge(identity))
            gate.inspect_exec_terminal(token, exec_id, inspect=lambda identity: {
                "ID": identity, "Running": False, "ExitCode": 0})
            gate.finish(token, success=True)
        finally:
            gate.__exit__(None, None, None)

        with BaselineGate(repository) as restarted:
            result = restarted.inspect_exec("completed-exec")
            self.assertEqual((result["state"], result["cessation"]), ("complete", "proven"))
            self.assertTrue(result["ok"])
            self.assertTrue(result["fenced"])
            self.assertEqual(result["ingress"], "denied")


class InstalledWorkerReleaseTests(unittest.TestCase):
    def release_fixture(self, capabilities):
        owner = OwnerLocal("a" * 24, os.geteuid(), Path(tempfile.gettempdir()), "b" * 24,
                           LocalHostingPolicy("caddy", "127.0.0.1", "/synthetic-engine.sock"))
        binding = {
            "schema_version": 1,
            "installation_id": "1" * 32,
            "incarnation": "2" * 32,
            "machine_identity": owner.machine_identity,
            "ownership_marker": "3" * 24,
            "runtime_revision": owner.revision,
            "policy_revision": "policy-1",
            "policy_digest": "4" * 64,
            "execution_capabilities": dict(capabilities),
            "layout_kind": "owner",
        }
        descriptor = WorkerDescriptor(binding["installation_id"], binding["incarnation"],
            binding["runtime_revision"], binding["policy_digest"], "sha256:" + "5" * 64,
            "6" * 64)
        extension = {"digest": descriptor.digest, "descriptor": descriptor.as_mapping()}
        port = SimpleNamespace(
            read_binding=lambda: copy.deepcopy(binding),
            validate_current=lambda _old: copy.deepcopy(binding),
            read_extension=lambda _name, _current: copy.deepcopy(extension),
        )
        image = {"image_id": descriptor.image_id, "source_digest": descriptor.source_digest,
                 "platform": descriptor.platform, "protocol": descriptor.protocol}
        engine = SimpleNamespace(worker_image=Mock(return_value=image))
        with patch("sandbox.hosting.baselines.release.require_current"):
            release = VerifiedWorkerRelease.from_installed_port(
                port, owner, engine, expected_source_digest="6" * 64)
        return release, binding, extension

    def test_installed_binding_is_rechecked_and_execution_capability_is_required(self):
        release, binding, _extension = self.release_fixture({WORKER_CAPABILITY: 1})
        binding["policy_digest"] = "7" * 64
        with patch("sandbox.hosting.baselines.release.require_current"):
            with self.assertRaises(BaselineError):
                release.require()

        release, _binding, _extension = self.release_fixture({})
        with patch("sandbox.hosting.baselines.release.require_current"):
            release.require()
            with self.assertRaises(BaselineError):
                release.require(effects=True)

    def test_installed_descriptor_is_bound_to_registered_release_digest(self):
        release, _binding, extension = self.release_fixture({WORKER_CAPABILITY: 1})
        extension["digest"] = "0" * 64
        with patch("sandbox.hosting.baselines.release.require_current"):
            with self.assertRaises(BaselineError):
                release.require()


class WorkerFrameTests(unittest.TestCase):
    def frame_mapping(self, *, nonce="a" * 32, action="inspect"):
        return {"schema_version": 1, "action": action, "expected_source_digest": "b" * 64,
                "request_nonce": nonce, "archive_owner_uid": os.geteuid(),
                "archive_sha256": "c" * 64, "archive_bytes": 1}

    def test_entry_rejects_a_frame_from_another_handshake_nonce(self):
        encoded = json.dumps(self.frame_mapping(nonce="d" * 32), separators=(",", ":")).encode()
        output = io.StringIO()
        fake_sys = SimpleNamespace(stdin=SimpleNamespace(buffer=io.BytesIO(encoded)), stdout=output)
        with patch.object(worker_entry, "sys", fake_sys), \
                patch.object(worker_entry, "_handshake", return_value="a" * 32), \
                patch.object(worker_entry, "_fixed_execute") as execute:
            self.assertEqual(worker_entry.main(), 1)
        execute.assert_not_called()
        result = json.loads(output.getvalue())
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"]["code"], "baseline_worker_protocol")

    def test_capture_summary_repeats_action_nonce_and_archive_digest(self):
        with tempfile.TemporaryDirectory(prefix="baseline-worker-frame-") as directory:
            root = Path(directory)
            database, wordpress, archive, scratch = (root / name for name in
                ("database", "wordpress", "archive", "scratch"))
            for path in (database, wordpress, archive, scratch):
                path.mkdir(mode=0o700)
                path.chmod(0o700)
            (database / "pages").write_bytes(b"fixture database")
            (wordpress / "wp-content").mkdir(mode=0o700)
            (wordpress / "wp-content" / "uploads").mkdir(mode=0o700)
            (wordpress / "wp-content" / "uploads" / "picture.txt").write_bytes(b"fixture")
            (wordpress / "wp-config.php").write_bytes(b"fixture configuration")
            descriptors = [os.open(path, os.O_RDONLY | os.O_DIRECTORY) for path in
                           (database, wordpress, archive, scratch)]
            try:
                nonce = "e" * 32
                frame = worker_entry.WorkerFrame(1, "capture", "f" * 64, nonce,
                                                  os.geteuid(), None, None)
                summary = worker_entry.execute_frame(frame, database_fd=descriptors[0],
                    wordpress_fd=descriptors[1], archive_bundle_fd=descriptors[2], scratch_fd=descriptors[3])
            finally:
                for descriptor in descriptors:
                    os.close(descriptor)
        self.assertEqual(set(summary), {"schema_version", "ok", "action", "request_nonce",
                                        "archive_bytes", "archive_sha256"})
        self.assertEqual((summary["action"], summary["request_nonce"]), ("capture", "e" * 32))
        self.assertIs(summary["ok"], True)
        self.assertGreater(summary["archive_bytes"], 0)
        self.assertEqual(len(summary["archive_sha256"]), 64)

    def test_frame_rejects_duplicate_fields_and_invalid_action_or_digest(self):
        encoded = json.dumps(self.frame_mapping(), separators=(",", ":")).encode()
        duplicate = encoded[:-1] + b',"action":"capture"}'
        for candidate in (duplicate,
                          json.dumps(self.frame_mapping(action="delete"), separators=(",", ":")).encode(),
                          json.dumps({**self.frame_mapping(), "expected_source_digest": "Z" * 64},
                                     separators=(",", ":")).encode()):
            with self.subTest(candidate=candidate):
                with self.assertRaises(BaselineError):
                    worker_entry.parse_frame(candidate)
