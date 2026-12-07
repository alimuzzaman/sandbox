"""Actual factory/gate/original ledger completion with fixture native ports.

Only installation/source observations, lease command transport and runtime
readiness are synthetic. Native repository locks and factory ordering are real.
No engine, host, credential or network effects are performed.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from sandbox.hosting.baselines import BaselineError
from sandbox.hosting.baselines.gate import BaselineGate
from sandbox.hosting.baselines.models import OwnerWriterRequest
from sandbox.hosting.baselines.operations import OwnerJobOperation
from sandbox.hosting.owner_authority import InstalledOwnerAuthority, _KEY as authority_key
from sandbox.hosting.owner_writer import RegisteredOwnerWriter, compose_registered_owner_writer
from sandbox.jobs.models import JobSubmission, SourceIdentity
from sandbox.jobs.registry import JobRepository
from tests import test_host_generic_owner as source_fixture
from tests.test_host_baseline_worker_release import MemoryGateRepository


class OwnerCompletionTests(unittest.TestCase):
    def setUp(self):
        fixture = source_fixture.GenericOwnerTargetTests('runTest')
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.fixture = fixture
        self.target = source_fixture.read_registered_owner_target(name='hub')
        self.request = OwnerWriterRequest('hub', self.target.project, self.target.environment,
            self.target.incarnation, self.target.copy_id, 'heal', 'factory:original')
        jobs = JobRepository(fixture.root / 'runtime/jobs/registry.sqlite3')
        self.addCleanup(jobs.close)
        source = SourceIdentity('sha256:' + hashlib.sha256(str(fixture.source).encode()).hexdigest(), 'e' * 40)
        row, _ = jobs.accept(JobSubmission(kind='test', project_root=str(fixture.source),
            project_identity='fixture-project', target_kind='local', workspace_label='default',
            argv=('synthetic-worker',), deadline_seconds=30, request_id=self.request.request_id, source=source))
        jobs.transition(row['job_id'], 'queued')
        jobs.transition(row['job_id'], 'running')
        jobs.put_process_identity(row['job_id'], host_boot_id='12345678-1234-1234-1234-123456789abc',
            supervisor_pid=234, supervisor_start_identity='fixture-supervisor', supervisor_nonce_hash='a' * 64,
            child_pid=235, child_pgid=235, child_start_identity='fixture-child')
        self.enterContext(patch('sandbox.delivery.admission.validate_durable_context', return_value={
            'job_id': row['job_id'], 'request_id': self.request.request_id, 'source_commit': 'e' * 40}))
        self.enterContext(patch('sandbox.hosting.baselines.operations.require_current'))
        self.operation = OwnerJobOperation.from_current_job(fixture.owner, self.request, self.target,
                                                            source_root=fixture.source)
        binding = {'installation_id': '1' * 32, 'incarnation': '2' * 32,
            'machine_identity': fixture.owner.machine_identity, 'runtime_revision': fixture.owner.revision,
            'policy_digest': '3' * 64, 'execution_capabilities': {'hosted_owner_writer_v1': 1}}
        authority = InstalledOwnerAuthority(fixture.owner, json.dumps(binding).encode(), authority_key)
        self.enterContext(patch.object(InstalledOwnerAuthority, 'require_current', return_value=binding))
        self.enterContext(patch('sandbox.hosting.owner_writer.read_current_owner_authority', return_value=authority))
        self.commands = []
        def run(_self, command, **kwargs):
            self.commands.append(command)
            return SimpleNamespace(returncode=0, stdout='')
        self.enterContext(patch('sandbox.hosting.owner_writer.LocalTransport.run', run))
        self.enterContext(patch('sandbox.commands.hosting._observe_host_runtime', return_value={}))
        self.enterContext(patch('sandbox.commands.hosting._classify_host_observation', return_value={}))
        self.enterContext(patch('sandbox.commands.hosting._host_observation_is_exact_ready', return_value=True))
        repository = MemoryGateRepository()
        repository.target, repository.incarnation = self.target.canonical, self.target.incarnation
        self.gate = self.enterContext(BaselineGate(repository))
        token = self.gate.claim_writer('apply', 'fixture-initial')
        self.gate.quiesce(token)
        self.gate.finish(token, success=True)

    def complete(self):
        with compose_registered_owner_writer(self.operation, gate=self.gate) as writer:
            writer.request_success()
            self.assertTrue(self.gate.safety()['fenced'])
        return writer

    def test_completed_observer_requires_full_factory_exit_and_cannot_authorize_effects(self):
        with compose_registered_owner_writer(self.operation, gate=self.gate) as writer:
            writer.request_success()
            with self.assertRaises(BaselineError):
                writer.require_completed()
            repository, key = self.target.owner_native_mutation
            with self.assertRaises(TimeoutError):
                with repository.effect_lock(key, timeout_seconds=0.001):
                    self.fail('native owner lock was not held')
        # The native scope exited before public completion can be observed.
        with repository.effect_lock(key, timeout_seconds=0.001):
            writer.require_completed()
        self.assertFalse(self.gate.safety()['fenced'])
        self.assertEqual(self.gate.inspect_writer(self.request.request_id)['job_id'], self.operation.job_id)
        with self.assertRaises(BaselineError):
            writer.require_current()
        writer.retire_completed()
        self.assertTrue(self.commands[-1].endswith(' retire'))
        with self.assertRaises(BaselineError):
            writer.require_completed()

    def test_native_exit_failure_cannot_publish_success(self):
        from sandbox.hosting.recovery.repository import RecoveryRepository
        original = RecoveryRepository.effect_lock
        @contextmanager
        def fail_after_release(repository, key, **kwargs):
            with original(repository, key, **kwargs):
                yield
            raise OSError('synthetic lock exit failure')
        with patch.object(RecoveryRepository, 'effect_lock', fail_after_release):
            with self.assertRaises(OSError):
                self.complete()
        status = self.gate.inspect_writer(self.request.request_id)
        self.assertEqual(status['state'], 'uncertain')
        self.assertTrue(status['fenced'])

    def test_other_thread_or_issued_deadline_cannot_observe_completed_authority(self):
        writer = self.complete()
        with ThreadPoolExecutor(max_workers=1) as executor:
            error = executor.submit(writer.require_completed).exception()
        self.assertIsInstance(error, BaselineError)
        self.assertFalse(self.gate.safety()['fenced'])
        with patch('sandbox.hosting.baselines.operations.time.monotonic',
                   return_value=self.operation.deadline_monotonic + 1):
            with self.assertRaises(BaselineError):
                writer.require_completed()
        self.assertTrue(self.gate.safety()['fenced'])

    def test_no_caller_built_instance_or_postretirement_retry_is_a_completion(self):
        unissued = object.__new__(RegisteredOwnerWriter)
        with self.assertRaises(BaselineError):
            unissued.require_completed()
        writer = self.complete()
        writer.retire_completed()
        with self.assertRaises(BaselineError):
            writer.retire_completed()
        # Final ledger/publication failure may deny the same historical success.
        writer.withhold_success()
        self.assertTrue(self.gate.safety()['fenced'])
        self.assertEqual(self.gate.inspect_writer(self.request.request_id)['state'], 'complete')

    def test_invalid_denial_document_never_leaves_ingress_released(self):
        writer = self.complete()
        with patch.object(self.gate, '_validate', side_effect=BaselineError('baseline_evidence_unavailable', 'fixture')):
            with self.assertRaises(BaselineError):
                writer.withhold_success()
        self.assertTrue(self.gate.safety()['fenced'])
