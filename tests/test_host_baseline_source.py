"""Offline behavior checks for the incomplete hosted baseline integration."""
from __future__ import annotations

import copy
from contextlib import contextmanager
from dataclasses import replace
import json
import os
from pathlib import Path
import struct
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from sandbox.hosting.baselines import BaselineError
from sandbox.hosting.baselines.gate import BaselineGate
from sandbox.hosting.baselines.models import BaselineRequest, Capability, DRIVER
from sandbox.hosting.baselines.targets import HostedSiteTarget
from sandbox.hosting.baselines import wordpress, worker
from tests.subprocess_support import run_test_process


@unittest.skip('owner-local CLI/MCP wiring is not built')
class CliUnavailableTests(unittest.TestCase):
    def test_owner_local_status_refuses_before_bootstrap_or_network(self):
        with tempfile.TemporaryDirectory(prefix='cli-guard-') as temporary:
            root = Path(temporary)
            guards = root / 'guards'
            guards.mkdir()
            attempted = root / 'network-attempt'
            (guards / 'sitecustomize.py').write_text(
                'import socket\nimport urllib.request\nfrom pathlib import Path\n'
                'def deny(*args, **kwargs):\n'
                f'    Path({str(attempted)!r}).write_text("network attempted")\n'
                '    raise RuntimeError("network forbidden by source check")\n'
                'socket.socket.connect = deny\n'
                'socket.create_connection = deny\n'
                'urllib.request.urlopen = deny\n')
            sandbox_home = root / 'sandbox-home'
            user_home = root / 'user-home'
            result = run_test_process(
                ('./sb', 'host', 'status', '--here', '--name', 'demo', '--json'),
                env={'HOME': str(user_home), 'SANDBOX_HOME': str(sandbox_home),
                     'XDG_CACHE_HOME': str(root / 'cache'), 'SANDBOX_AUTO_UPDATE': '0',
                     'PYTHONPATH': str(guards), 'PYTHONDONTWRITEBYTECODE': '1'},
                cwd=Path(__file__).resolve().parents[1], capture_output=True,
                text=True, timeout=60)
            self.assertNotEqual(result.returncode, 0)
            payload = json.loads(result.stdout)
            self.assertEqual(payload['code'], 'host_local_unavailable')
            self.assertEqual(payload['health']['state'], 'unavailable')
            self.assertEqual(payload['state_record'], 'unobserved')
            self.assertFalse(sandbox_home.exists())
            self.assertFalse(user_home.exists())
            self.assertFalse(attempted.exists())


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='archive-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.db, self.wp, self.work = (self.root / name for name in ('db', 'wp', 'work'))
        for directory in (self.db, self.wp, self.work):
            directory.mkdir(mode=0o700)
        (self.db / 'table.dat').write_bytes(b'database pages')
        (self.wp / 'wp-content' / 'uploads').mkdir(parents=True)
        (self.wp / 'wp-content' / 'uploads' / 'picture.txt').write_bytes(b'upload bytes')
        (self.wp / 'wp-config.php').write_bytes(b'private synthetic configuration')
        (self.wp / 'wp-includes').mkdir()
        (self.wp / 'wp-includes' / 'core.php').write_bytes(b'excluded core')
        self.dbfd = self.open_dir(self.db)
        self.wpfd = self.open_dir(self.wp)
        self.workfd = self.open_dir(self.work)
        self.archive = self.root / 'archive'
        self.fd = os.open(self.archive, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
        self.addCleanup(os.close, self.fd)

    def open_dir(self, directory):
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, fd)
        return fd

    def capture(self, **kwargs):
        return worker.capture(self.dbfd, self.wpfd, self.fd, **kwargs)

    def refusal(self, function, *args, code=None, **kwargs):
        with self.assertRaises(BaselineError) as raised:
            function(*args, **kwargs)
        if code:
            self.assertEqual(raised.exception.code, code)
        self.assertNotIn(str(self.root), str(raised.exception))

    def test_capture_inspect_private_manifest_round_trip_excludes_core(self):
        manifest = self.capture()
        self.assertEqual(worker.inspect_archive(self.fd), manifest)
        self.assertEqual(worker.ArchiveManifest.parse(manifest.as_mapping()), manifest)
        self.assertEqual(manifest.scope, ('database', 'wp-content', 'wp-config.php'))
        self.assertEqual({item.path for item in manifest.members}, {
            'database', 'database/table.dat', 'wp-content', 'wp-content/uploads',
            'wp-content/uploads/picture.txt', 'wp-config.php'})
        self.assertEqual(manifest.archive_bytes, self.archive.stat().st_size)
        self.assertEqual((self.wp / 'wp-includes/core.php').read_bytes(), b'excluded core')

    def test_corrupt_payload_is_refused(self):
        self.capture()
        last = os.fstat(self.fd).st_size - 1
        os.pwrite(self.fd, b'X', last)
        self.refusal(worker.inspect_archive, self.fd, code='baseline_archive_integrity')

    def test_trailing_bytes_and_truncation_are_refused(self):
        self.capture()
        size = os.fstat(self.fd).st_size
        os.pwrite(self.fd, b'X', size)
        self.refusal(worker.inspect_archive, self.fd)
        os.ftruncate(self.fd, size - 1)
        self.refusal(worker.inspect_archive, self.fd)

    def test_archive_manifest_rejects_traversal_and_outside_roots(self):
        manifest = self.capture()
        for path in ('../escape', '/absolute', 'database/../escape',
                     'wp-content//file', 'wp-content/./file',
                     'wp-content/back\\slash', 'wp-config.php/child', 'wp-includes/core.php'):
            with self.subTest(path=path):
                value = manifest.as_mapping()
                value['members'][1]['path'] = path
                self.refusal(worker.ArchiveManifest.parse, value)

    def test_wire_archive_rejects_link_and_special_member_kinds(self):
        manifest = self.capture()
        original = self.archive.read_bytes()
        magic = b'SBBASELINE\x00\x01\n'
        old_length = struct.unpack('!Q', original[len(magic):len(magic) + 8])[0]
        payload = original[len(magic) + 8 + old_length:]
        for kind in ('symlink', 'hardlink', 'fifo', 'device'):
            with self.subTest(kind=kind):
                value = {'version': 1, 'members': manifest.as_mapping()['members']}
                value['members'][1]['kind'] = kind
                encoded = json.dumps(value, sort_keys=True, separators=(',', ':')).encode()
                raw = magic + struct.pack('!Q', len(encoded)) + encoded + payload
                os.ftruncate(self.fd, 0)
                os.pwrite(self.fd, raw, 0)
                self.refusal(worker.inspect_archive, self.fd)

    def test_source_symlink_is_refused(self):
        (self.wp / 'wp-content/link').symlink_to(self.root / 'outside')
        self.refusal(self.capture)
        self.assertFalse((self.root / 'outside').exists())

    def test_source_hardlink_is_refused(self):
        os.link(self.db / 'table.dat', self.wp / 'wp-content/linked')
        self.refusal(self.capture)

    @unittest.skipUnless(hasattr(os, 'mkfifo'), 'platform has no FIFO support')
    def test_source_fifo_is_refused_without_opening_it(self):
        os.mkfifo(self.wp / 'wp-content/pipe')
        self.refusal(self.capture)

    def test_capture_respects_each_configured_bound(self):
        for limits in (worker.ArchiveLimits(max_members=3), worker.ArchiveLimits(max_depth=2),
                       worker.ArchiveLimits(max_file_bytes=1), worker.ArchiveLimits(max_total_bytes=1),
                       worker.ArchiveLimits(max_manifest_bytes=1)):
            with self.subTest(limits=limits):
                self.refusal(self.capture, limits=limits, code='baseline_archive_limits')
                self.assertEqual(os.fstat(self.fd).st_size, 0)

    def test_inspection_respects_manifest_and_archive_bounds(self):
        self.capture()
        for limits in (worker.ArchiveLimits(max_members=3), worker.ArchiveLimits(max_file_bytes=1),
                       worker.ArchiveLimits(max_manifest_bytes=1), worker.ArchiveLimits(max_total_bytes=1)):
            with self.subTest(limits=limits):
                self.refusal(worker.inspect_archive, self.fd, limits=limits)

    def test_nonprivate_and_nonempty_archive_storage_refused(self):
        os.fchmod(self.fd, 0o644)
        self.refusal(self.capture, code='baseline_archive_storage')
        os.fchmod(self.fd, 0o600)
        os.write(self.fd, b'existing')
        self.refusal(self.capture, code='baseline_archive_storage')

    def mutate_current(self):
        (self.db / 'table.dat').write_bytes(b'new database')
        (self.db / 'extra').write_bytes(b'remove me')
        (self.wp / 'wp-content/uploads/picture.txt').unlink()
        (self.wp / 'wp-content/new').write_bytes(b'remove me too')
        (self.wp / 'wp-config.php').write_bytes(b'new configuration')

    def files(self):
        return {str(path.relative_to(self.root)): path.read_bytes()
                for directory in (self.db, self.wp) for path in directory.rglob('*') if path.is_file()}

    @unittest.skipIf(hasattr(os, 'O_TMPFILE'), 'native platform supports anonymous restore')
    def test_unsupported_restore_does_not_mutate_current_storage(self):
        manifest = self.capture()
        self.mutate_current()
        before = self.files()
        self.refusal(worker.restore, self.dbfd, self.wpfd, self.fd, scratch_fd=self.workfd,
                     expected=manifest, code='baseline_archive_unsupported')
        self.assertEqual(self.files(), before)

    @unittest.skipUnless(sys.platform == 'linux' and hasattr(os, 'O_TMPFILE'),
                         'restore requires Linux O_TMPFILE')
    def test_linux_restore_replaces_complete_fixed_scope_preserving_core(self):
        try:
            probe = os.open('.', os.O_RDWR | os.O_TMPFILE, 0o600, dir_fd=self.workfd)
        except OSError:
            self.skipTest('scratch filesystem does not support O_TMPFILE')
        os.close(probe)
        before = self.files()
        manifest = self.capture()
        self.mutate_current()
        result = worker.restore(self.dbfd, self.wpfd, self.fd,
                                scratch_fd=self.workfd, expected=manifest)
        self.assertEqual(result, manifest)
        self.assertEqual(self.files(), before)


def target():
    capability = Capability(1, DRIVER, 'web', 'wordpress', 'db', 'database', ('web', 'wp-init'),
                            ('/usr/local/bin/site-guard', 'status'))
    return HostedSiteTarget('project', 'dev', 'demo', 'a' * 8, 'i-' + 'a' * 32,
                            capability, 'sha256:' + 'b' * 64, 'c' * 24,
                            ('db', 'web', 'wp-init'), ('wp-init',), 8080, ('demo.example.test',),
                            None, '/', (200,), 'd' * 40, 'sha256:' + 'e' * 64, 'apply-1', 'job-1')


class FakeEngine:
    """A bounded synchronous port; never communicates with a runtime."""
    def __init__(self, hosted):
        self.rows = {}
        self.events = []
        self.outside_user = False
        self.unclean_db = False
        self.database_ready_result = True
        for index, service in enumerate(hosted.services, 1):
            identity = str(index) * 64
            init = service in hosted.init_services
            database = service == hosted.capability.database_service
            self.rows[identity] = {
                'service': service, 'image': 'sha256:' + 'f' * 64,
                'labels': {'com.docker.compose.oneoff': 'False',
                           'com.docker.compose.config-hash': 'a' * 64},
                'state': {'Status': 'exited' if init else 'running', 'Running': not init,
                          'ExitCode': 0, 'Paused': False, 'Restarting': False,
                          'Dead': False, 'OOMKilled': False},
                'host_config': {'Privileged': False, 'Devices': [], 'CapAdd': [],
                                'NetworkMode': 'project_default',
                                'PortBindings': {'80/tcp': [{'HostIp': '127.0.0.1', 'HostPort': str(hosted.loopback_port)}]}
                                    if service == hosted.capability.wordpress_service else {},
                                'RestartPolicy': {'Name': 'no' if init else 'unless-stopped'}},
                'mounts': [{'Type': 'volume', 'RW': True,
                            'Name': 'db-volume' if database else 'wp-volume',
                            'Destination': '/var/lib/mysql' if database else '/var/www/html'}]}

    def containers(self):
        return list(self.rows)

    def container(self, identity):
        return copy.deepcopy(self.rows[identity])

    def volume(self, name):
        return {'driver': 'local', 'scope': 'local', 'options': False,
                'volume': 'database' if name == 'db-volume' else 'wordpress'}

    def volume_users(self, name):
        return [identity for identity, row in self.rows.items()
                if row['mounts'][0]['Name'] == name] + (['9' * 64] if self.outside_user else [])

    def stop(self, identity, *, clean_database):
        service = self.rows[identity]['service']
        self.events.append(('stop', service, clean_database))
        if clean_database and self.unclean_db:
            raise BaselineError('baseline_writer_busy', 'database cessation unproven')
        self.rows[identity]['state'].update(Running=False, Status='exited')

    def start(self, identity):
        self.events.append(('start', self.rows[identity]['service']))
        self.rows[identity]['state'].update(Running=True, Status='running')

    def database_ready(self, identity, service, *, timeout):
        self.events.append(('database-ready', service))
        if self.rows[identity]['service'] != service:
            raise AssertionError('readiness observed a different database')
        return self.database_ready_result


class ColdLayoutTests(unittest.TestCase):
    def setUp(self):
        self.target = target()
        self.engine = FakeEngine(self.target)

    def test_successful_exited_initializer_is_never_restarted(self):
        layout = wordpress.inspect_layout(self.engine, self.target)
        self.assertEqual(layout.running, ('db', 'web'))
        wordpress.stop_writers(self.engine, self.target, layout, require_authority=lambda: None)
        self.assertEqual(self.engine.events, [('stop', 'web', False), ('stop', 'db', True)])
        wordpress.restart_previous(self.engine, self.target, layout, require_authority=lambda: None,
                                   deadline=float(time.monotonic() + 30))
        self.assertEqual(self.engine.events[-3:], [('start', 'db'), ('database-ready', 'db'), ('start', 'web')])

    def test_database_readiness_is_observed_before_dependent_writer_starts(self):
        layout = wordpress.inspect_layout(self.engine, self.target)
        wordpress.stop_writers(self.engine, self.target, layout, require_authority=lambda: None)
        self.engine.events.clear()
        observations = iter((False, False, True))
        original = self.engine.database_ready
        def observe(*args, **kwargs):
            original(*args, **kwargs)
            return next(observations)
        self.engine.database_ready = Mock(side_effect=observe)
        with patch.object(wordpress.time, 'sleep'):
            wordpress.restart_previous(self.engine, self.target, layout, require_authority=lambda: None,
                                       deadline=float(time.monotonic() + 30))
        self.assertEqual(self.engine.events, [('start', 'db'), ('database-ready', 'db'),
                         ('database-ready', 'db'), ('database-ready', 'db'), ('start', 'web')])

    def test_readiness_timeout_or_authority_revocation_prevents_dependent_start(self):
        for failure in ('timeout', 'revoked'):
            with self.subTest(failure=failure):
                runtime = FakeEngine(self.target)
                layout = wordpress.inspect_layout(runtime, self.target)
                wordpress.stop_writers(runtime, self.target, layout, require_authority=lambda: None)
                runtime.events.clear()
                revoked = []
                def authority():
                    if revoked:
                        raise BaselineError('baseline_target_fenced', 'original authority revoked')
                def observe(identity, service, *, timeout):
                    runtime.events.append(('database-ready', service))
                    revoked.append(True)
                    return False
                runtime.database_ready = observe
                with patch.object(wordpress.time, 'monotonic', side_effect=(100.0, 100.0, 102.0)):
                    with self.assertRaises(BaselineError) as caught:
                        wordpress.restart_previous(runtime, self.target, layout,
                            require_authority=authority if failure == 'revoked' else lambda: None,
                            deadline=101.0)
                self.assertEqual(caught.exception.code, 'baseline_target_fenced' if failure == 'revoked'
                                 else 'baseline_database_unready')
                self.assertEqual(runtime.events, [('start', 'db'), ('database-ready', 'db')])

    def test_extra_container_is_refused_before_stopping(self):
        self.engine.rows['9' * 64] = copy.deepcopy(next(iter(self.engine.rows.values())))
        with self.assertRaises(BaselineError):
            wordpress.inspect_layout(self.engine, self.target)
        self.assertEqual(self.engine.events, [])

    def test_outside_volume_user_is_refused_before_stopping(self):
        self.engine.outside_user = True
        with self.assertRaises(BaselineError):
            wordpress.inspect_layout(self.engine, self.target)
        self.assertEqual(self.engine.events, [])

    def test_running_initializer_is_refused(self):
        for row in self.engine.rows.values():
            if row['service'] == 'wp-init':
                row['state'].update(Running=True, Status='running')
        with self.assertRaises(BaselineError):
            wordpress.inspect_layout(self.engine, self.target)
        self.assertEqual(self.engine.events, [])

    def test_unclean_database_stop_cannot_advance_to_restart(self):
        layout = wordpress.inspect_layout(self.engine, self.target)
        self.engine.unclean_db = True
        with self.assertRaises(BaselineError):
            wordpress.stop_writers(self.engine, self.target, layout, require_authority=lambda: None)
        with self.assertRaises(BaselineError):
            wordpress.restart_previous(self.engine, self.target, layout, require_authority=lambda: None,
                                       deadline=float(time.monotonic() + 30))
        self.assertFalse(any(event[0] == 'start' for event in self.engine.events))

    def test_authority_loss_prevents_first_effect(self):
        layout = wordpress.inspect_layout(self.engine, self.target)
        def denied():
            raise BaselineError('baseline_target_fenced', 'authority lost')
        with self.assertRaises(BaselineError):
            wordpress.stop_writers(self.engine, self.target, layout, require_authority=denied)
        self.assertEqual(self.engine.events, [])

    def test_authority_rechecked_before_database_stop(self):
        layout = wordpress.inspect_layout(self.engine, self.target)
        calls = []
        def authority():
            calls.append(None)
            if len(calls) == 3:
                raise BaselineError('baseline_target_fenced', 'authority lost')
        with self.assertRaises(BaselineError):
            wordpress.stop_writers(self.engine, self.target, layout, require_authority=authority)
        self.assertEqual(self.engine.events, [('stop', 'web', False)])


class MemoryRepository:
    def __init__(self):
        self.target = SimpleNamespace(key='project/dev', project='project', environment='dev')
        self.incarnation = 'i-' + 'a' * 32
        self.document = None
        self.fail_commit = False

    @contextmanager
    def writer(self):
        yield

    def read_authority(self):
        return copy.deepcopy(self.document)

    def commit_authority(self, document):
        if self.fail_commit:
            raise OSError('synthetic durability failure')
        self.document = copy.deepcopy(document)


class GateTests(unittest.TestCase):
    def setUp(self):
        self.repository = MemoryRepository()
        self.gate = BaselineGate(self.repository)
        self.gate.__enter__()
        self.addCleanup(self.gate.__exit__, None, None, None)
        token = self.gate.claim_writer('apply', 'initial')
        self.gate.quiesce(token)
        self.gate.finish(token, success=True)

    def writer(self):
        token = self.gate.claim_writer('exec', 'writer-1')
        self.gate.quiesce(token)
        return token

    def request(self, request_id='snapshot-1'):
        return BaselineRequest('local', 'local-' + 'b' * 24, None, 'demo', 'project', 'dev',
                               self.repository.incarnation, 'a' * 8, 'snapshot', 'initial', request_id)

    def admit(self, request):
        return self.gate.admit(request, capability_digest='c' * 64,
                               authority_digest='d' * 64, job_id='job-1')

    def test_unknown_exec_start_never_releases_or_accepts_terminal_evidence(self):
        token = self.writer()
        identity = 'e' * 64
        self.gate.track_exec(token, identity)
        with self.assertRaises(BaselineError):
            self.gate.dispatch_exec(token, identity, start=lambda _identity, _ack: None)
        observations = []
        with self.assertRaises(BaselineError):
            self.gate.inspect_exec_terminal(token, identity, inspect=lambda value: observations.append(value))
        self.assertEqual(observations, [])
        with self.assertRaises(BaselineError):
            self.gate.finish(token, success=True)
        self.assertTrue(self.gate.safety()['fenced'])

    def test_exec_terminal_inspection_occurs_after_start_acknowledgement(self):
        token = self.writer()
        identity = 'e' * 64
        self.gate.track_exec(token, identity)
        events = []
        def start(value, acknowledge):
            events.append(('start', value))
            acknowledge(value)
            events.append(('acknowledged', value))
        self.gate.dispatch_exec(token, identity, start=start)
        with self.assertRaises(BaselineError):
            self.gate.finish(token, success=True)
        def inspect(value):
            events.append(('inspect', value))
            return {'ID': value, 'Running': False, 'ExitCode': 0}
        self.gate.inspect_exec_terminal(token, identity, inspect=inspect)
        self.gate.finish(token, success=True)
        self.assertEqual([event[0] for event in events], ['start', 'acknowledged', 'inspect'])
        self.assertFalse(self.gate.safety()['fenced'])

    def test_created_exec_cannot_be_promoted_by_terminal_inspection(self):
        token = self.writer()
        identity = 'e' * 64
        self.gate.track_exec(token, identity)
        with self.assertRaises(BaselineError):
            self.gate.inspect_exec_terminal(token, identity,
                inspect=lambda value: self.fail('inspection before acknowledged start'))
        self.assertTrue(self.gate.safety()['fenced'])

    def test_failed_and_uncertain_results_block_fresh_writer_and_replay_release(self):
        for uncertain in (False, True):
            with self.subTest(uncertain=uncertain):
                repository = MemoryRepository()
                with BaselineGate(repository) as gate:
                    token = gate.claim_writer('apply', 'apply')
                    gate.quiesce(token)
                    gate.finish(token, success=True)
                    request = self.request()
                    kwargs = {'capability_digest': 'c' * 64, 'authority_digest': 'd' * 64, 'job_id': 'job-1'}
                    accepted = gate.admit(request, **kwargs)
                    gate.finish(accepted['token'], success=False, uncertain=uncertain, code='driver_failed')
                    replay = gate.admit(request, **kwargs)
                    self.assertTrue(replay['replayed'])
                    self.assertTrue(replay['result']['fenced'])
                    self.assertEqual(replay['result']['state'], 'uncertain' if uncertain else 'failed')
                    with self.assertRaises(BaselineError):
                        gate.claim_writer('exec', 'new-writer')
                    with self.assertRaises(BaselineError):
                        gate.admit(replace(request, request_id='new-snapshot'), **kwargs)

    def test_historical_success_replay_does_not_release_an_active_fence(self):
        request = self.request()
        admitted = self.admit(request)
        self.gate.quiesce(admitted['token'])
        self.gate.finish(admitted['token'], success=True)
        self.writer()
        replay = self.admit(request)
        self.assertEqual(replay['result']['state'], 'complete')
        self.assertTrue(replay['result']['fenced'])
        self.assertEqual(replay['result']['ingress'], 'denied')

    def test_replay_with_changed_binding_is_refused(self):
        request = self.request()
        self.admit(request)
        with self.assertRaises(BaselineError) as raised:
            self.admit(replace(request, snapshot='different'))
        self.assertEqual(raised.exception.code, 'baseline_request_conflict')

    def test_gate_restart_keeps_historical_success_denied(self):
        self.gate.__exit__(None, None, None)
        with BaselineGate(self.repository) as restarted:
            self.assertTrue(restarted.safety()['fenced'])
            with self.assertRaises(BaselineError):
                restarted.claim_writer('exec', 'new-writer')

    def test_failed_publication_cannot_release_ingress(self):
        token = self.writer()
        identity = 'e' * 64
        self.gate.track_exec(token, identity)
        self.gate.dispatch_exec(token, identity, start=lambda value, acknowledge: acknowledge(value))
        self.gate.inspect_exec_terminal(token, identity,
            inspect=lambda value: {'ID': value, 'Running': False, 'ExitCode': 0})
        self.repository.fail_commit = True
        with self.assertRaises(OSError):
            self.gate.finish(token, success=True)
        self.assertTrue(self.gate.safety()['fenced'])
        with self.assertRaises(BaselineError):
            with self.gate.ingress_request():
                self.fail('failed publication admitted ingress')
