"""Pre-effect original admission uses real peer/job seals with source fixtures.

No lifetime, capacity, runtime or provider claim is required for authentication.
Registered recipe observations and kernel credentials are synthetic ports.
"""
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import socket
import unittest
from unittest.mock import patch

from sandbox.hosting.baselines import BaselineError
from sandbox.hosting.owner_authority import InstalledOwnerAuthority, OwnerListenerAuthority, _KEY as authority_key
from sandbox.hosting.owner_job_admission import OriginalPeerAdmission, require_original_peer_admission
from sandbox.hosting.owner_peers import authenticate_owner_peer
from sandbox.hosting.owner_plans import (
    OwnerPreparationRequest, OwnerRecipeSelection, read_planned_owner_target, read_prepared_owner_target,
)
from sandbox.hosting.endpoints.authority import CanonicalTarget
from sandbox.hosting.recovery.repository import RecoveryRepository
from tests import test_host_peer_admission as original_fixture

try:
    from sandbox.hosting.shared_credentials.authentication import require_authenticated, AuthenticationError
    from sandbox.hosting.shared_credentials.owner_authentication import authenticate_owner_operation
    from sandbox.hosting.shared_credentials.resolver import RegisteredCredentialRecipe, RegisteredCredentialResolver
    shared_credentials_installed = True
except ModuleNotFoundError as error:
    if error.name is None or not error.name.startswith('sandbox.hosting.shared_credentials'):
        raise
    shared_credentials_installed = False


@unittest.skipUnless(shared_credentials_installed, 'requires the integrated shared-credential package')
class FreshOwnerInvocationTests(unittest.TestCase):
    def setUp(self):
        fixture = original_fixture.OriginalOwnerPeerAdmissionTests('runTest')
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.fixture = fixture
        canonical = CanonicalTarget.for_owner(fixture.owner, fixture.target.project, fixture.target.environment)
        repository = RecoveryRepository(fixture.home / 'native/hosts.json', fixture.home / 'native/locks')
        native = ((repository, 'owner/' + canonical.project + '/' + canonical.environment),)
        body = b'version: 1\nproject: fixture-project\n'
        self.recipe = RegisteredCredentialRecipe(fixture.owner, canonical, fixture.target.name,
            'fixture-project', fixture.target.project, fixture.target.environment, fixture.target.source_revision,
            fixture.root, fixture.root, fixture.root / 'sandbox.hosting.yml', hashlib.sha256(body).hexdigest(),
            '2' * 40, '3' * 64, fixture.root / 'artifact.tar', '4' * 64,
            (), native, native[0], {}, (), body)
        self.resolver = RegisteredCredentialResolver(home=fixture.home)
        self.enterContext(patch.object(RegisteredCredentialResolver, 'read_invocation_recipe',
                                      side_effect=lambda *a, **kw: self.recipe))
        self.enterContext(patch('sandbox.hosting.owner_plans.require_owner'))
        self.selection = OwnerRecipeSelection('fixture-project', 'fixture-profile', fixture.target.environment,
            fixture.target.source_revision, fixture.target.name, self.recipe.registration_digest)
        self.plan = read_planned_owner_target(self.resolver, selection=self.selection)
        policy = {'revision': 'admitted-owner-v1', 'admitted_operator': 'owner', 'approved_sudo': True}
        self.binding = dict(schema_version=1, installation_id='1' * 32, incarnation='2' * 32,
            machine_identity=fixture.owner.machine_identity, ownership_marker='3' * 24,
            runtime_revision=fixture.owner.revision, policy_revision='admitted-owner-v1',
            policy_digest=hashlib.sha256(json.dumps(policy, sort_keys=True, separators=(',', ':')).encode()).hexdigest(),
            execution_capabilities={'hosted_owner_writer_v1': 1}, layout_kind='owner')
        authority = InstalledOwnerAuthority(fixture.owner, json.dumps(self.binding).encode(), authority_key)
        self.enterContext(patch.object(InstalledOwnerAuthority, 'require_current', return_value=self.binding))
        self.enterContext(patch('sandbox.installation.binding.validate_current', return_value=self.binding))
        # A real held listener is used. The connection's kernel tuple is the
        # existing explicitly synthetic port in the original-job fixture.
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(listener.close)
        # Stay below Darwin's AF_UNIX limit inside a nested worker directory.
        listener.bind(str(fixture.home / 'peer.sock'))
        listener.listen(1)
        # SO_ACCEPTCONN is Linux-only on this platform. Its observation is a
        # fixture port; production verification remains strict and unchanged.
        import os
        def listener_identity(value, _uid):
            info = os.fstat(value.fileno())
            return info.st_dev, info.st_ino
        self.enterContext(patch('sandbox.hosting.owner_authority._listener_identity', side_effect=listener_identity))
        scope = OwnerListenerAuthority.from_supervisor(authority, self.plan, listener)
        self.addCleanup(scope.close)
        self.peer = authenticate_owner_peer(scope, object())
        self.request = OwnerPreparationRequest(fixture.target.name, fixture.target.project,
                                               fixture.target.environment, fixture.request.request_id)

    def admission(self):
        return OriginalPeerAdmission.from_authenticated_peer(self.peer, self.request, self.plan,
            job_id=self.fixture.job_id, expected_argv=self.fixture.argv)

    def test_authenticate_original_owner_before_allocating_target_or_preflight(self):
        with patch('sandbox.hosting.lifetime.hoststore.Store.peek_owned', side_effect=AssertionError('lifetime read')), \
             patch('sandbox.hosting.lifetime.hoststore.Store.lock', side_effect=AssertionError('claim lock')):
            admitted = self.admission()
            actor = authenticate_owner_operation(admitted)
            self.assertEqual(require_authenticated(actor), actor.principal_id)
            self.assertEqual(actor.service_principal, 'owner:' + '1' * 32 + ':' + str(self.fixture.owner.uid))
        self.assertEqual(actor.via, 'owner-peer')
        self.assertIsNone(admitted.initiating_control_receipt)
        self.assertFalse(hasattr(self.plan, 'copy_id'))
        self.assertFalse(hasattr(self.plan, 'incarnation'))
        self.assertFalse((self.fixture.home / 'runtime/target-lifetimes').exists())
        with self.assertRaises(BaselineError):
            require_original_peer_admission(admitted)

    def test_recipe_revision_change_revokes_actor_before_any_credential_grant(self):
        admitted = self.admission()
        actor = authenticate_owner_operation(admitted)
        self.recipe = replace(self.recipe, registration_digest='5' * 64)
        with self.assertRaises(AuthenticationError):
            require_authenticated(actor)

        with self.assertRaises(BaselineError):
            self.plan.require_current()

    def test_caller_cannot_select_latest_registration_or_invent_prepared_receipt(self):
        with self.assertRaises(BaselineError):
            read_planned_owner_target(self.resolver,
                selection=replace(self.selection, registration_revision='5' * 64))
        with self.assertRaises(ValueError):
            read_prepared_owner_target({'committed': True}, intent={}, plan=self.plan)
        with self.assertRaises(BaselineError):
            OriginalPeerAdmission.from_authenticated_peer({'uid': self.fixture.owner.uid}, self.request,
                self.plan, job_id=self.fixture.job_id, expected_argv=self.fixture.argv)

    def test_cancellation_revokes_pre_effect_actor_without_a_runtime_operation(self):
        actor = authenticate_owner_operation(self.admission())
        self.fixture.repository.transition(self.fixture.job_id, 'cancelling')
        with self.assertRaises(AuthenticationError):
            require_authenticated(actor)


@unittest.skipIf(shared_credentials_installed, 'covers the seam before shared credentials are integrated')
class SharedCredentialSeamTests(unittest.TestCase):
    def test_plans_refuse_without_shared_credential_package(self):
        from sandbox.hosting import owner_plans
        for placeholder in (owner_plans.RegisteredCredentialRecipe, owner_plans.RegisteredCredentialResolver):
            with self.subTest(placeholder=placeholder.__name__), self.assertRaises(TypeError):
                placeholder()
        with self.assertRaises(BaselineError):
            read_planned_owner_target(object(), selection=None)


class OriginalKernelDeadlineTests(unittest.TestCase):
    def test_boot_relative_original_start_bounds_new_admission(self):
        from sandbox.hosting.owner_job_admission import _kernel_remaining
        with patch('sandbox.hosting.owner_job_admission.os.sysconf', return_value=100), \
             patch('sandbox.hosting.owner_job_admission.time.CLOCK_BOOTTIME', 7, create=True), \
             patch('sandbox.hosting.owner_job_admission.time.clock_gettime', return_value=100):
            self.assertEqual(_kernel_remaining({'child_start_identity': '9000'}, 30), 20)
            for invalid in ({}, {'child_start_identity': 'opaque'}, {'child_start_identity': '1'}):
                with self.subTest(value=invalid), self.assertRaises(BaselineError):
                    _kernel_remaining(invalid, 30)
