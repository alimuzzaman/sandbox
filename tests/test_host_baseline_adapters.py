"""Offline public refusal contracts; no installed baseline runtime is implied."""
from __future__ import annotations

import copy
import inspect
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from sandbox.hosting.baselines.adapters import baseline_adapter_factory
from tests.subprocess_support import run_test_process


MCP_ROOT = Path(__file__).resolve().parents[1] / 'mcp' / 'wp-server'
sys.path.insert(0, str(MCP_ROOT))


class LegacyWriterRefusalTests(unittest.TestCase):
    def test_baseline_declaration_refuses_before_controller_writer_or_source_callback(self):
        from sandbox.commands import hosting
        validated = {'site_baseline': {'version': 1}}
        for invoke in (hosting._with_host_writer_lock, hosting._with_host_effect_lease):
            callback = Mock()
            with self.subTest(invoke=invoke.__name__), patch.object(hosting, 'RecoveryRepository') as repository:
                with self.assertRaises(hosting.hosting.HostingRefusal) as caught:
                    invoke(validated, 'fixture', callback)
                self.assertEqual(caught.exception.code, 'site_baseline_unsupported')
                repository.assert_not_called()
                callback.assert_not_called()


@unittest.skip('owner-local CLI/MCP wiring is deferred; see docs/plans/miu-baselines-and-owner-runtime.md')
class BaselineAdapterTests(unittest.TestCase):
    def setUp(self):
        from dependencies import ToolDependencies
        from tools import hosting_baselines
        self.tools = hosting_baselines
        server = SimpleNamespace(tool=lambda: lambda function: function)
        self.factory = Mock(side_effect=baseline_adapter_factory)
        hosting_baselines.register(server, ToolDependencies({
            'hosting_baseline_service_factory': self.factory}))

    def test_real_cli_and_mcp_share_refusal_before_bootstrap_or_network(self):
        cases = [
            ('snapshot', {'here': True}, 'initial', 'original-request', False),
            ('snapshot', {'remote': 'fixture'}, 'initial', 'original-request', False),
            ('reset', {'here': True}, 'initial', 'reset-request', False),
            ('reset', {'remote': 'fixture'}, 'initial', 'reset-request', True),
            ('baseline-status', {'here': True}, None, 'original-request', False),
            ('baseline-status', {'remote': 'fixture'}, None, 'original-request', False),
            ('snapshot', {'here': True, 'remote': 'fixture'}, 'initial', 'request-1', False),
            ('snapshot', {}, 'initial', 'request-1', False),
            ('snapshot', {'remote': '../bad'}, 'initial', 'request-1', False),
            ('snapshot', {'here': True}, '../bad', 'request-1', False),
            ('snapshot', {'here': True}, 'initial', '../bad', False),
        ]
        for action, selection, snapshot, request_id, confirm in cases:
            with self.subTest(action=action, selection=selection, snapshot=snapshot, confirm=confirm):
                with tempfile.TemporaryDirectory(prefix='baseline-cli-') as temporary:
                    root = Path(temporary)
                    guards = root / 'guards'
                    guards.mkdir()
                    attempted = root / 'network-attempt'
                    (guards / 'sitecustomize.py').write_text(
                        'import socket, urllib.request\nfrom pathlib import Path\n'
                        'def deny(*args, **kwargs):\n'
                        f'    Path({str(attempted)!r}).write_text("network attempted")\n'
                        '    raise RuntimeError("source check forbids network")\n'
                        'socket.socket.connect = deny\n'
                        'socket.create_connection = deny\n'
                        'urllib.request.urlopen = deny\n')
                    argv = ['./sb', 'host', 'stack', action, '--name', 'demo',
                            '--request-id', request_id, '--json']
                    if selection.get('here'):
                        argv.append('--here')
                    if selection.get('remote'):
                        argv.extend(['--remote', selection['remote']])
                    if snapshot is not None:
                        argv.extend(['--snapshot', snapshot])
                    if confirm:
                        argv.append('--confirm')
                    result = run_test_process(argv, cwd=MCP_ROOT.parents[1], env={
                        'HOME': str(root / 'absent-home'),
                        'SANDBOX_HOME': str(root / 'absent-sandbox'),
                        'XDG_CACHE_HOME': str(root / 'absent-cache'),
                        'SANDBOX_AUTO_UPDATE': '0', 'PYTHONPATH': str(guards),
                        'PYTHONDONTWRITEBYTECODE': '1'}, capture_output=True, text=True, timeout=60)
                    arguments = dict(name='demo', request_id=request_id, **selection)
                    if action != 'baseline-status':
                        arguments['snapshot'] = snapshot
                    if action == 'reset':
                        arguments['confirm'] = confirm
                    function = getattr(self.tools, 'host_stack_' + action.replace('-', '_'))
                    expected = function(**arguments)
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertEqual(json.loads(result.stdout), expected)
                    self.assertFalse(expected['ok'])
                    self.assertEqual(expected['state'], 'refused')
                    self.assertTrue(expected['fenced'])
                    self.assertEqual(expected['ingress'], 'unknown')
                    if expected['code'] in {'host_local_unavailable', 'baseline_unsupported'}:
                        self.assertEqual(expected['request_id'], request_id)
                    for name in ('absent-home', 'absent-sandbox', 'absent-cache', 'network-attempt'):
                        self.assertFalse((root / name).exists())

    def test_optin_manifest_has_exact_tools_and_single_dependency(self):
        from dependencies import ToolDependencies
        from tools.manifest import DEFAULT_MCP_GROUPS, built_in_tool_registry, project_default_groups
        for groups in (DEFAULT_MCP_GROUPS, project_default_groups('wordpress'),
                       project_default_groups('compose')):
            self.assertNotIn('hosting_baselines', groups)
        registry = built_in_tool_registry(('hosting_baselines',))
        spec, = registry.specs()
        expected = ('host_stack_snapshot', 'host_stack_reset', 'host_stack_baseline_status')
        self.assertEqual(spec.dependencies, ('hosting_baseline_service_factory',))
        self.assertEqual(spec.owner, 'tools.hosting_baselines')
        self.assertEqual(spec.tool_names, expected)
        registered = []
        registry.compose(SimpleNamespace(tool=lambda: lambda function: registered.append(function.__name__)),
                         ToolDependencies({'hosting_baseline_service_factory': baseline_adapter_factory}))
        self.assertEqual(tuple(registered), expected)
        for name in expected:
            parameters = inspect.signature(getattr(self.tools, name)).parameters
            allowed = {'name', 'snapshot', 'request_id', 'here', 'remote', 'confirm'}
            self.assertLessEqual(set(parameters), allowed)

    def test_status_only_forwards_original_request_without_mutation_arguments(self):
        adapter = SimpleNamespace(request=Mock(return_value={'fixture': 'observation'}))
        self.factory.side_effect = None
        self.factory.return_value = adapter
        self.assertEqual(self.tools.host_stack_baseline_status('demo', 'original-request', here=True),
                         {'fixture': 'observation'})
        adapter.request.assert_called_once_with('baseline-status', name='demo',
            request_id='original-request', here=True, remote=None)


@unittest.skip('owner-local CLI/MCP wiring is deferred; see docs/plans/miu-baselines-and-owner-runtime.md')
class DestroyEvidenceTests(unittest.TestCase):
    def test_unproven_destruction_keeps_copy_ports_and_source(self):
        from sandbox.commands import host_stack
        from sandbox.hosting import destroy
        record = {'project': 'project', 'environment': 'dev', 'copy_id': 'copy',
                  'ports': {'web': 12345}, 'worktrees': ['synthetic-source'],
                  'checkout': 'synthetic-checkout', 'manifest': 'absent-manifest'}
        remote = {**record, 'compose_project': 'project-dev', 'owner': {'label': 'fixture'}}
        for response in (None, {}, [], {'state': None}, {'state': 'absent'},
                         {'state': 'unknown'}, {'state': 'destroyed'}):
            with self.subTest(response=response), tempfile.TemporaryDirectory() as temporary:
                original = copy.deepcopy(record)
                registry = Mock()
                registry.get_for_endpoint.return_value = record
                locked = Mock()
                locked.__enter__ = Mock(return_value=registry)
                locked.__exit__ = Mock(return_value=False)
                store = Mock()
                store.list.return_value = {'stacks': [remote]}
                endpoint = SimpleNamespace(public=lambda: {'kind': 'remote', 'id': 'fixture'})
                with patch.object(host_stack.stack_registry, 'locked', return_value=locked), \
                     patch.object(host_stack, '_entry', return_value={}), \
                     patch.object(host_stack, '_endpoint', return_value=endpoint), \
                     patch.object(host_stack, '_owner_checkout', return_value='synthetic-checkout'), \
                     patch.object(host_stack, '_caller', return_value={'label': 'fixture'}), \
                     patch.object(host_stack, '_store', return_value=store), \
                     patch.object(host_stack, '_remote_stack', return_value=remote), \
                     patch.object(host_stack, '_refuse_if_active'), \
                     patch.object(host_stack, '_remove_worktree') as remove, \
                     patch.object(host_stack.stack_registry, 'stack_dir', return_value=Path(temporary) / 'absent'), \
                     patch.object(destroy, 'execute', return_value=response):
                    args = SimpleNamespace(confirm=True, name='demo', remote='fixture', force_owner=False,
                                           lock_wait=600)
                    if response == {'state': 'destroyed'}:
                        result = host_stack._down(args)
                        self.assertEqual(result['released_ports'], record['ports'])
                        store.call.assert_called_once()
                        registry.delete_for_endpoint.assert_called_once()
                        remove.assert_called_once()
                    else:
                        with self.assertRaises(host_stack.StackCommandError) as caught:
                            host_stack._down(args)
                        self.assertEqual(caught.exception.code, host_stack.DESTROY_FAILED)
                        store.call.assert_not_called()
                        registry.delete_for_endpoint.assert_not_called()
                        remove.assert_not_called()
                        self.assertEqual(record, original)


class JobDeadlineProjectionTests(unittest.TestCase):
    def test_private_deadline_matches_retained_submission_and_default_stays_payload_free(self):
        from sandbox.jobs.models import JobSubmission, SourceIdentity
        from sandbox.jobs.owner_evidence import read_owner_job_evidence
        from sandbox.jobs.registry import JobRepository, read_delivery_job_evidence
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'jobs.sqlite3'
            repository = JobRepository(path)
            try:
                submission = JobSubmission(kind='test', project_root='/synthetic/project',
                    project_identity='fixture', target_kind='local', workspace_label='default',
                    argv=('fixture-private-payload',), deadline_seconds=317, request_id='deadline-request',
                    source=SourceIdentity('sha256:fixture'))
                row, _ = repository.accept(submission)
                before = repository.get(row['job_id'])
                default = read_delivery_job_evidence(path, row['job_id'])
                private = read_owner_job_evidence(path, row['job_id'], include_deadline=True)
                self.assertEqual(set(default['job']), {
                    'job_id', 'request_id', 'request_digest', 'project_root', 'project_identity',
                    'target_kind', 'remote_name', 'workspace_id', 'lifecycle', 'source_identity',
                    'source_commit', 'source_dirty_digest', 'accepted_at', 'started_at', 'finished_at'})
                self.assertEqual(set(default['submitted']), {
                    'version', 'request_id', 'project_root', 'project_identity', 'source_identity',
                    'source_commit', 'source_dirty_digest', 'target_kind', 'remote_name'})
                self.assertNotIn('deadline_seconds', default['job'])
                self.assertNotIn('deadline_seconds', default['submitted'])
                self.assertEqual(private['job'].pop('deadline_seconds'), 317)
                self.assertEqual(private['submitted'].pop('deadline_seconds'),
                                 repository.submission_snapshot(row['job_id'])['deadline_seconds'])
                self.assertEqual(default, private)
                self.assertNotIn('fixture-private-payload', json.dumps(default))
                self.assertNotIn('submission_json', json.dumps(default))
                self.assertEqual(repository.get(row['job_id']), before)
            finally:
                repository.close()
