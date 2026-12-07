"""Runtime-neutral source boundaries. Installation, Git and runtime are fixtures.

Real private filesystem checks, metadata reader and typed target are exercised;
no installed service, engine, native Keychain or external host is contacted.
"""
from dataclasses import replace
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from sandbox.config.hosting_local import LocalHostingPolicy
from sandbox.hosting.endpoints.models import EndpointRefusal, OwnerLocal
from sandbox.hosting.owner_targets import read_registered_owner_target, require_current
from sandbox.hosting.owner_writer import RegisteredOwnerWriter, compose_registered_owner_writer
from sandbox.hosting.baselines import BaselineError


class GenericOwnerTargetTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.owner = OwnerLocal('a' * 24, os.geteuid(), self.root, 'b' * 24,
            LocalHostingPolicy('caddy', '127.0.0.1', '/synthetic-engine.sock'))
        self.stacks = self.root / 'stacks'
        self.stack = self.stacks / 'hub'
        self.source = self.root / 'source'
        for path in (self.root / 'runtime', self.stacks, self.stack, self.source):
            path.mkdir(mode=0o700)
        self.manifest = self.stack / 'sandbox.hosting.yml'
        self.manifest.write_text('project: hub\nservices: {hub: {image: fixture}}\n')
        self.registry = self.stacks / 'registry.json'
        self.registry.write_text('{}')
        self.registry.chmod(0o600)
        self.record = {'project': 'hub', 'environment': 'fixture', 'copy_id': 'c' * 8,
            'incarnation': 'i-' + 'd' * 32, 'manifest': str(self.manifest),
            'worktrees': [str(self.source)], 'commit': 'e' * 40,
            'owner_authority_digest': self.owner.authority_digest, 'owner_revision': self.owner.revision}
        self.lifetime = {'state': 'active', 'copy_id': 'c' * 8, 'slug': 'hub',
            'target_binding': {'version': 1, 'incarnation': self.record['incarnation']}}
        prefix = 'sandbox.hosting.owner_targets.'
        for name, value in (('owner_local', self.owner), ('stack_registry.stacks_dir', self.stacks),
                            ('stack_registry.stack_dir', self.stack), ('stack_registry.registry_path', self.registry),
                            ('stack_registry.read', {}), ('stack_registry.Registry.get_for_endpoint', self.record)):
            self.enterContext(patch(prefix + name, return_value=value))
        self.enterContext(patch(prefix + 'require_owner'))
        self.enterContext(patch('sandbox.hosting.endpoints.repository.require_current'))
        self.enterContext(patch(prefix + 'Store.peek_owned', side_effect=lambda *a, **kw: self.lifetime))
        self.validated = {'project': 'hub', 'project_root': str(self.source)}
        self.validation = self.enterContext(patch(prefix + '_hosting.validate_manifest',
                                                  side_effect=lambda *a: self.validated))
        def git(_root, *args):
            if args == ('rev-parse', '--show-toplevel'):
                return str(self.source)
            if args == ('rev-parse', 'HEAD'):
                return 'e' * 40
            if args[0] == 'status':
                return ''
            return 'f' * 40
        self.git = self.enterContext(patch(prefix + '_git', side_effect=git))

    def test_hub_target_has_real_source_and_native_key_without_wordpress(self):
        with patch('sandbox.hosting.baselines.wordpress.inspect_layout', side_effect=AssertionError('WP used')):
            target = read_registered_owner_target(name='hub')
            self.assertEqual(target.source_root, self.source)
            self.assertEqual(target.source_commit, 'e' * 40)
            self.assertEqual(target.source_tree, 'f' * 40)
            self.assertEqual(target.owner_native_mutation[1], 'owner/hub/fixture')
            self.assertEqual(require_current(target), target)

    def test_missing_host_identity_is_not_created_by_read(self):
        del self.lifetime['target_binding']
        before = tuple(self.root.rglob('*'))
        with self.assertRaises(EndpointRefusal) as error:
            read_registered_owner_target(name='hub')
        self.assertEqual(error.exception.code, 'host_target_identity_unavailable')
        self.assertEqual(tuple(self.root.rglob('*')), before)
        self.git.assert_not_called()

    def test_copy_or_incarnation_mismatch_is_not_an_alias(self):
        for key, value in (('copy_id', '0' * 8), ('target_binding', {'version': 1, 'incarnation': 'i-' + '0' * 32})):
            original = self.lifetime[key]
            self.lifetime[key] = value
            with self.subTest(key=key), self.assertRaises(EndpointRefusal):
                read_registered_owner_target(name='hub')
            self.lifetime[key] = original

    def test_rebound_manifest_or_record_revokes_existing_typed_target(self):
        target = read_registered_owner_target(name='hub')
        self.manifest.write_text('project: changed\n')
        with self.assertRaises(EndpointRefusal):
            require_current(target)
        with self.assertRaises(EndpointRefusal):
            require_current(replace(target, name='another'))

    def test_symlink_manifest_and_unregistered_source_refuse(self):
        self.record['worktrees'] = []
        with self.assertRaises(EndpointRefusal):
            read_registered_owner_target(name='hub')
        self.record['worktrees'] = [str(self.source)]
        body = self.stack / 'elsewhere.yml'
        self.manifest.rename(body)
        self.manifest.symlink_to(body)
        with self.assertRaises(EndpointRefusal):
            read_registered_owner_target(name='hub')

    def test_manifest_change_during_parse_refuses(self):
        def changed(*_args):
            self.manifest.write_text('project: changed-during-parse\n')
            return self.validated
        self.validation.side_effect = changed
        with self.assertRaises(EndpointRefusal):
            read_registered_owner_target(name='hub')


class GenericOwnerWriterTests(unittest.TestCase):
    def test_mapping_cannot_enter_generic_factory(self):
        with patch('sandbox.hosting.owner_writer.read_current_owner_authority') as authority:
            with self.assertRaises(BaselineError):
                with compose_registered_owner_writer({'job_id': 'wire'}, gate={}):
                    self.fail('wire mapping admitted')
            authority.assert_not_called()

    def test_hub_runtime_completion_does_not_require_wp_worker_guard_or_storage(self):
        fixture = GenericOwnerTargetTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        target = read_registered_owner_target(name='hub')
        writer = object.__new__(RegisteredOwnerWriter)
        writer.target, writer._specialization = target, None
        writer.require_current = Mock()
        writer.operation = Mock(deadline_monotonic=10**12)
        writer.operation.request.action = 'apply'
        with patch('sandbox.commands.hosting._observe_host_runtime', return_value={}) as observe, \
             patch('sandbox.commands.hosting._classify_host_observation', return_value={}), \
             patch('sandbox.commands.hosting._host_observation_is_exact_ready', return_value=True), \
             patch('sandbox.hosting.baselines.wordpress.inspect_layout', side_effect=AssertionError('WP used')):
            writer._validate_runtime_ready()
        observe.assert_called_once()

    def test_generic_observer_cannot_complete_a_declared_wp_target(self):
        fixture = GenericOwnerTargetTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        writer = object.__new__(RegisteredOwnerWriter)
        writer.target = read_registered_owner_target(name='hub')
        writer._specialization = None
        fixture.validated['site_baseline'] = {'version': 1}
        with patch('sandbox.commands.hosting._observe_host_runtime') as observe:
            with self.assertRaises(BaselineError) as error:
                writer._validate_runtime_ready()
            self.assertEqual(error.exception.code, 'host_baseline_specialization_required')
            observe.assert_not_called()


class GenericHostIncarnationTests(unittest.TestCase):
    def test_fresh_host_identity_is_not_wordpress_specific_and_retry_keeps_it(self):
        from sandbox.hosting.lifetime import hoststore
        from tests import test_target_lifetime as fixture
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        request = fixture._request('claim', record=fixture.stack_record())
        first = hoststore.handle(request, home, free_paths=())
        self.assertTrue(first['ok'], first)
        record = first['result']['record']
        self.assertNotIn('baseline_binding', record)
        self.assertRegex(record['target_binding']['incarnation'], r'^i-[0-9a-f]{32}$')
        again = hoststore.handle(request, home, free_paths=())
        self.assertTrue(again['ok'], again)
        self.assertEqual(record['target_binding'], again['result']['record']['target_binding'])

    def test_wire_claim_cannot_choose_target_identity(self):
        from sandbox.hosting.lifetime import hoststore
        from tests import test_target_lifetime as fixture
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        chosen = {'version': 1, 'incarnation': 'i-' + 'a' * 32}
        request = fixture._request('claim', record=fixture.stack_record(target_binding=chosen))
        result = hoststore.handle(request, home, free_paths=())
        # Echoed host records stay claimable; a client value is never adopted.
        self.assertTrue(result['ok'], result)
        stored = result['result']['record']['target_binding']
        self.assertNotEqual(stored, chosen)
        self.assertRegex(stored['incarnation'], r'^i-[0-9a-f]{32}$')
