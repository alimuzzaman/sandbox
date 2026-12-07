"""Root-run joint scope definitions; not installed-host acceptance.

Actual credential admission/ledger/broker and 085 proof issuer/gate are used.
The registered resolver, installation/image observations, host lease transport,
consumer and repository durability are fixture ports. No engine or host effects.
"""
import copy
import importlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from sandbox.config.hosting_local import LocalHostingPolicy
from sandbox.hosting.baselines import BaselineError
from sandbox.hosting.baselines.gate import BaselineGate
from sandbox.hosting.baselines.held_writer import _compose_current_writer, require_held_writer
from sandbox.hosting.baselines.operations import OwnerJobOperation
from sandbox.hosting.baselines.models import OwnerWriterRequest
from sandbox.hosting.baselines.release import VerifiedWorkerRelease, WorkerDescriptor
from sandbox.hosting.endpoints.authority import CanonicalTarget, TargetOwnership
from sandbox.hosting.endpoints.models import OwnerLocal
from tests.test_host_baseline_worker_release import MemoryGateRepository

try:
    credential_fixture = importlib.import_module('tests.test_host_credentials_delivery_revalidation')
except ModuleNotFoundError as error:
    if error.name != 'tests.test_host_credentials_delivery_revalidation':
        raise
    credential_fixture = None


@unittest.skipIf(credential_fixture is None, 'requires integrated 086 cb1f478 source')
class JointCredentialWriterTests(unittest.TestCase):
    def setUp(self):
        service = credential_fixture.service
        real_binding, real_require = service._host_binding, service._require_host_writer
        original_parse = credential_fixture.parse_operation
        def parse(encoded, actor):
            body = json.loads(encoded)
            body['expected_installation']['execution_capabilities'] = {'hosted_baseline_worker_v1': 1}
            body['target_ref']['copy_id'] = 'a' * 8
            return original_parse(json.dumps(body).encode(), actor)
        fixture = credential_fixture.DeliveryAuthorityRevalidationTests(
            'test_resolver_revoked_while_secret_resolution_waits_prevents_delivery')
        self.addCleanup(fixture.doCleanups)
        with patch.object(credential_fixture, 'parse_operation', side_effect=parse):
            fixture.setUp()
        self.fixture, self.service = fixture, service
        # Replace only the synthetic host validator in the 086 fixture. The
        # registered resolver and native lease/image observations stay synthetic.
        self.enterContext(patch.object(service, '_host_binding', side_effect=real_binding))
        self.enterContext(patch.object(service, '_require_host_writer', side_effect=real_require))
        installation = fixture.intent.expected_installation
        root = Path(fixture.jobs.path).parent
        owner = OwnerLocal(installation.machine_identity, os.geteuid(), root,
            installation.runtime_revision, LocalHostingPolicy('caddy', '127.0.0.1', '/synthetic-engine.sock'))
        binding = json.loads(fixture.intent.canonical_json())['expected_installation']
        descriptor = WorkerDescriptor(installation.installation_id, installation.incarnation,
            installation.runtime_revision, installation.policy_digest, 'sha256:' + '8' * 64, '9' * 64)
        extension = {'digest': descriptor.digest, 'descriptor': descriptor.as_mapping()}
        port = SimpleNamespace(read_binding=lambda: copy.deepcopy(binding),
            validate_current=lambda _old: copy.deepcopy(binding),
            read_extension=lambda _name, _binding: copy.deepcopy(extension))
        image = {'image_id': descriptor.image_id, 'source_digest': descriptor.source_digest,
                 'platform': descriptor.platform, 'protocol': descriptor.protocol}
        self.enterContext(patch('sandbox.hosting.baselines.release.require_current'))
        release = VerifiedWorkerRelease.from_installed_port(port, owner,
            SimpleNamespace(worker_image=Mock(return_value=image)), expected_source_digest=descriptor.source_digest)
        canonical = CanonicalTarget.for_owner(owner, 'fixture-project', 'fixture')
        repository = MemoryGateRepository()
        repository.target, repository.incarnation = canonical, fixture.intent.target_ref.incarnation
        self.gate = self.enterContext(BaselineGate(repository))
        self.token = self.gate.claim_writer('apply', fixture.intent.request_id)
        self.gate.quiesce(self.token)
        ownership = TargetOwnership(canonical, fixture.intent.request_id,
            Mock(return_value=SimpleNamespace(returncode=0)), Mock(),
            {'path': canonical.lease_path, 'token': 'a' * 32, 'owner': 'b' * 32})
        request = OwnerWriterRequest('fixture', canonical.project, canonical.environment,
            repository.incarnation, 'a' * 8, 'apply', fixture.intent.request_id)
        target = SimpleNamespace(project=canonical.project, environment=canonical.environment,
            name='fixture', copy_id='a' * 8, incarnation=repository.incarnation,
            source_revision=fixture.intent.source_commit)
        context = {'request_id': request.request_id, 'source_commit': target.source_revision,
                   'job_id': 'original-job'}
        evidence = {'state': 'known', 'job': {'deadline_seconds': 30,
            'request_id': request.request_id, 'lifecycle': 'running', 'finished_at': None,
            'request_digest': 'sha256:' + 'a' * 64,
            'started_at': datetime.now(timezone.utc).isoformat()}, 'submitted': {'deadline_seconds': 30}}
        self.enterContext(patch('sandbox.delivery.admission.validate_durable_context', return_value=context))
        self.enterContext(patch('sandbox.jobs.owner_evidence.read_owner_job_evidence', return_value=evidence))
        self.enterContext(patch('sandbox.hosting.baselines.operations.require_current'))
        operation = OwnerJobOperation.from_current_job(owner, request, target, source_root=root)
        self.supervisor = _compose_current_writer(release=release, gate=self.gate,
            ownership=ownership, token=self.token, operation=operation)
        row = fixture.ledger.lookup(fixture.intent.request_scope(), operation_id=fixture.operation_id)
        self.expected = real_binding(fixture.intent, row, canonical.key)

    def test_successful_delivery_keeps_outer_writer_live_until_separate_completion(self):
        with self.supervisor.hold(self.expected) as issued:
            with self.service.held_credential_execution(self.fixture.receipt,
                    intent=self.fixture.intent, held_writer=issued,
                    canonical_target_key=self.expected.canonical_target_key,
                    native_mutations=((self.fixture.target, "fixture/fixture-project/fixture"),)):
                result = self.fixture.broker.consume(self.fixture.grant, 'fixture-app', 'joint-success')
            require_held_writer(issued, expected=self.expected)
            self.assertEqual(result, {'code': 'succeeded'})
            self.assertTrue(self.gate.safety()['fenced'])
        with self.assertRaises(BaselineError):
            require_held_writer(issued, expected=self.expected)
        self.assertTrue(self.gate.safety()['fenced'])
        self.fixture.consumer.consume.assert_called_once()

    def test_live_proof_rejects_other_thread_expiry_release_drift_and_rebound(self):
        from dataclasses import replace
        from concurrent.futures import ThreadPoolExecutor
        with self.supervisor.hold(self.expected) as issued:
            with ThreadPoolExecutor(max_workers=1) as pool:
                error = pool.submit(require_held_writer, issued, expected=self.expected)
                with self.assertRaises(BaselineError):
                    error.result(timeout=2)
            with self.assertRaises(BaselineError):
                require_held_writer(issued, expected=replace(self.expected, operation_id='different-operation'))
            with patch('sandbox.hosting.baselines.held_writer.time.monotonic',
                       return_value=self.supervisor._deadline + 1):
                with self.assertRaises(BaselineError):
                    require_held_writer(issued, expected=self.expected)
            # Only the private installation observation changes; the original
            # proof fields do not get rebound to the new policy.
            with patch.object(self.supervisor._release._port, 'validate_current',
                              side_effect=BaselineError('baseline_worker_unavailable', 'fixture drift')):
                with self.assertRaises(BaselineError):
                    require_held_writer(issued, expected=self.expected)
            require_held_writer(issued, expected=self.expected)

    def test_credential_revocation_retains_actual_gate_fence_and_revokes_issued_proof(self):
        self.fixture.revoke_during_resolution = True
        issued = None
        with self.assertRaises(self.service.CredentialExecutionError):
            with self.supervisor.hold(self.expected) as issued:
                with self.service.held_credential_execution(self.fixture.receipt,
                        intent=self.fixture.intent, held_writer=issued,
                        canonical_target_key=self.expected.canonical_target_key,
                        native_mutations=((self.fixture.target, "fixture/fixture-project/fixture"),)):
                    self.fixture.broker.consume(self.fixture.grant, 'fixture-app', 'joint-delivery')
        self.fixture.consumer.consume.assert_not_called()
        self.assertTrue(self.gate.safety()['fenced'])
        with self.assertRaises(BaselineError):
            require_held_writer(issued, expected=self.expected)
        with self.assertRaises(BaselineError):
            self.gate.claim_writer('apply', 'fresh-after-failure')
        row = self.fixture.ledger.lookup(self.fixture.intent.request_scope(), operation_id=self.fixture.operation_id)
        self.assertIs(row.state, credential_fixture.OperationState.EFFECTS_UNKNOWN)

    def test_actual_gate_revocation_during_consumer_prevents_success_completion(self):
        def consume(_slots):
            self.gate.finish(self.token, success=False, code='host_writer_uncertain', uncertain=True)
            return 'succeeded'
        self.fixture.consumer.consume.side_effect = consume
        with self.assertRaises(self.service.CredentialExecutionError):
            with self.supervisor.hold(self.expected) as issued:
                with self.service.held_credential_execution(self.fixture.receipt,
                        intent=self.fixture.intent, held_writer=issued,
                        canonical_target_key=self.expected.canonical_target_key,
                        native_mutations=((self.fixture.target, "fixture/fixture-project/fixture"),)):
                    self.fixture.broker.consume(self.fixture.grant, 'fixture-app', 'joint-delivery')
        self.fixture.consumer.consume.assert_called_once()
        self.assertTrue(self.gate.safety()['fenced'])
        row = self.fixture.ledger.lookup(self.fixture.intent.request_scope(), operation_id=self.fixture.operation_id)
        self.assertIs(row.state, credential_fixture.OperationState.EFFECTS_UNKNOWN)
