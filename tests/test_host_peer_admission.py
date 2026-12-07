"""Root-run retained-job bridge definitions; native peer/source ports are fixtures.

No actual listener, subprocess, engine, network or installed authority is used.
The job repository, original peer admission and operation wrapper are real.
"""
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import pickle
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from sandbox.config.hosting_local import LocalHostingPolicy
from sandbox.hosting.baselines import BaselineError
from sandbox.hosting.baselines.listeners import GateListenerDescriptors
from sandbox.hosting.baselines.models import OwnerWriterRequest
from sandbox.hosting.baselines.operations import OwnerJobOperation
from sandbox.hosting.baselines.peer_admission import OriginalPeerJob, invocation_digest
from sandbox.hosting.endpoints.models import OwnerLocal
from sandbox.jobs.models import JobSubmission, SourceIdentity
from sandbox.jobs.owner_evidence import read_owner_job_evidence
from sandbox.jobs.registry import JobRepository, read_delivery_job_evidence
from tests.test_host_baseline_source import target as fixture_target


class OriginalOwnerPeerAdmissionTests(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(tempfile.TemporaryDirectory(prefix='owner-peer-'))
        self.home = Path(temporary).resolve()
        self.root = self.home / 'source'
        self.root.mkdir(mode=0o700)
        self.owner = OwnerLocal('a' * 24, os.geteuid(), self.home, 'c' * 24,
                               LocalHostingPolicy('caddy', '127.0.0.1', '/synthetic-engine.sock'))
        self.target = fixture_target()
        self.request = OwnerWriterRequest(self.target.name, self.target.project, self.target.environment,
            self.target.incarnation, self.target.copy_id, 'exec', 'peer:original')
        self.argv = ('fixed-installed-owner-worker', 'exec', '--name', self.target.name,
                     '--request-id', self.request.request_id, '--', 'synthetic-command')
        self.path = self.home / 'runtime/jobs/registry.sqlite3'
        self.repository = JobRepository(self.path)
        self.addCleanup(self.repository.close)
        digest = 'sha256:' + hashlib.sha256(str(self.root).encode()).hexdigest()
        row, _ = self.repository.accept(JobSubmission(kind='test', project_root=str(self.root),
            project_identity='fixture-project', target_kind='local', workspace_label='default',
            argv=self.argv, deadline_seconds=30, request_id=self.request.request_id,
            source=SourceIdentity(digest, self.target.source_revision)))
        self.job_id = row['job_id']
        self.repository.transition(self.job_id, 'queued')
        self.repository.transition(self.job_id, 'running')
        self.boot = '12345678-1234-1234-1234-123456789abc'
        self.pid = 12345
        self.start = 'synthetic-start'
        self.repository.put_process_identity(self.job_id, host_boot_id=self.boot,
            supervisor_pid=12344, supervisor_start_identity='supervisor-start', supervisor_nonce_hash='a' * 64,
            child_pid=self.pid, child_pgid=self.pid, child_start_identity=self.start)
        self.credentials = (self.pid, self.owner.uid, 0)
        descriptors = object.__new__(GateListenerDescriptors)
        object.__setattr__(descriptors, 'release', SimpleNamespace(_owner=self.owner))
        object.__setattr__(descriptors, '_target', self.target)
        self.enterContext(patch.object(GateListenerDescriptors, 'require'))
        self.enterContext(patch('sandbox.hosting.owner_peers._peer_credentials',
                               side_effect=lambda _connection: self.credentials))
        self.peer = descriptors.authenticate_control(object())
        self.enterContext(patch('sandbox.hosting.owner_job_admission.HostedTargetRepository'))
        from sandbox.hosting import owner_job_admission as peer_admission
        peer_admission.HostedTargetRepository.return_value.require.return_value = self.target
        self.enterContext(patch('sandbox.hosting.owner_job_admission.os.getpgid', return_value=self.pid))
        self.enterContext(patch('sandbox.hosting.owner_job_admission._kernel_remaining', return_value=30))
        self.enterContext(patch('sandbox.hosting.owner_job_admission.capture_process_identity',
            side_effect=lambda _pid: SimpleNamespace(host_boot_id=self.boot, start_identity=self.start)))
        def source(_root, *args, **kwargs):
            if args == ('rev-parse', '--show-toplevel'):
                return str(self.root)
            if args == ('rev-parse', 'HEAD'):
                return self.target.source_revision
            return ''
        self.enterContext(patch('sandbox.hosting.owner_job_admission._git', side_effect=source))

    def operation(self, **changes):
        return OwnerJobOperation.from_authenticated_peer(self.peer,
            changes.get('request', self.request), self.target, job_id=self.job_id,
            expected_argv=changes.get('argv', self.argv))

    def test_original_retained_child_issues_operation_without_parent_context_frame(self):
        operation = self.operation()
        operation.require()
        self.assertEqual(operation.request, self.request)
        self.assertEqual(operation.job_id, self.job_id)
        self.assertEqual(operation.source_root, self.root)
        self.assertEqual(operation.source_revision, self.target.source_revision)

    def test_invocation_projection_is_optin_digest_only_and_readonly(self):
        before = self.repository.get(self.job_id)
        ordinary = read_delivery_job_evidence(self.path, self.job_id)
        private = read_owner_job_evidence(self.path, self.job_id, include_invocation=True)
        self.assertNotIn('invocation_digest', ordinary['submitted'])
        self.assertEqual(private['submitted'].pop('invocation_digest'), invocation_digest(self.argv))
        self.assertEqual(private, ordinary)
        self.assertNotIn('synthetic-command', json.dumps(private))
        self.assertEqual(self.repository.get(self.job_id), before)

    def test_wrong_invocation_or_target_cannot_borrow_a_running_job(self):
        with self.assertRaises(BaselineError):
            self.operation(argv=self.argv + ('changed',))
        with self.assertRaises(BaselineError):
            self.operation(request=replace(self.request, name='different-site'))

    def test_pid_reuse_uid_change_and_cancellation_revoke_original_operation(self):
        operation = self.operation()
        self.start = 'reused-pid-start'
        with self.assertRaises(BaselineError):
            operation.require()
        self.start = 'synthetic-start'
        self.credentials = (self.pid, self.owner.uid + 1, 0)
        with self.assertRaises(BaselineError):
            operation.require()
        self.credentials = (self.pid, self.owner.uid, 0)
        operation.require()
        self.repository.transition(self.job_id, 'cancelling')
        with self.assertRaises(BaselineError):
            operation.require()

    def test_client_context_fields_and_serialization_do_not_issue_peer_authority(self):
        with self.assertRaises(BaselineError):
            OriginalPeerJob.from_authenticated_peer({'pid': self.pid}, self.request, self.target,
                                                    job_id=self.job_id, expected_argv=self.argv)
        with self.assertRaises(TypeError):
            pickle.dumps(self.peer)
        with self.assertRaises(TypeError):
            pickle.dumps(self.operation()._peer_authority)

    def test_neutral_admission_exports_one_issuer_and_returns_original_operation(self):
        from sandbox.hosting.owner_job_admission import OriginalPeerAdmission, require_original_peer_admission
        self.assertIs(OriginalPeerAdmission, OriginalPeerJob)
        admitted = OriginalPeerAdmission.from_authenticated_peer(self.peer, self.request,
            self.target, job_id=self.job_id, expected_argv=self.argv)
        operation = require_original_peer_admission(admitted)
        self.assertIs(operation._peer_authority, admitted)
        self.assertIs(admitted.peer, self.peer)
        self.assertIsNone(admitted.initiating_control_receipt)
        self.assertEqual(operation.deadline_monotonic, admitted.deadline_monotonic)
        with self.assertRaises(BaselineError):
            require_original_peer_admission({'job_id': self.job_id})
        self.repository.transition(self.job_id, 'cancelling')
        with self.assertRaises(BaselineError):
            require_original_peer_admission(admitted)

    def test_original_request_grammar_survives_real_durable_registry(self):
        from sandbox.jobs.models import validate_request_id
        from sandbox.hosting.baselines.models import validate_request_id as host_validate
        accepted = 'r:' + 'a' * 62
        self.assertEqual(validate_request_id(accepted), host_validate(accepted))
        for invalid in (accepted + 'x', ':start', 'a/b', 'a b', 'a+b', 'a\n'):
            with self.subTest(value=invalid), self.assertRaises(ValueError):
                validate_request_id(invalid)
        self.assertEqual(read_delivery_job_evidence(self.path, self.job_id)['job']['request_id'],
                         'peer:original')
