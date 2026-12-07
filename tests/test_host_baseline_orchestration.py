"""Source regressions for private baseline ports, without an installed runtime."""
from __future__ import annotations

import base64
import copy
from dataclasses import replace
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import struct
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from sandbox.config.hosting_local import LocalHostingPolicy
from sandbox.core._hosting import render_autologin_mu_plugin
from sandbox.hosting.baselines import BaselineError, engine, login_state, operations, service, worker
from sandbox.hosting.baselines.gate import BaselineGate
from sandbox.hosting.baselines.models import BaselineRequest
from sandbox.hosting.baselines.repository import BaselineRepository
from sandbox.hosting.baselines.targets import LoginDeclaration
from sandbox.hosting.endpoints.authority import CanonicalTarget
from sandbox.hosting.endpoints.models import OwnerLocal
from tests.subprocess_support import run_test_process
from tests.test_host_baseline_source import FakeEngine, target


class ExecStreamTests(unittest.TestCase):
    nonce = 'a' * 32
    identity = 'e' * 64

    def frame(self, channel, data):
        return bytes([channel, 0, 0, 0]) + struct.pack('>I', len(data)) + data

    def stream(self, frames, *, require_authority=lambda: None, abort=None):
        connection = SimpleNamespace(sock=Mock(), close=Mock())
        response = SimpleNamespace(fp=io.BytesIO(b''.join(self.frame(*row) for row in frames)), close=Mock())
        stream = engine.ExecStream(connection, response, self.identity, self.nonce, 30,
            deadline=float(time.monotonic() + 30), require_authority=require_authority,
            abort=abort if abort is not None else Mock())
        self.addCleanup(stream.close)
        return stream

    def ready(self):
        return ('SB_READY_' + self.nonce + '\n').encode()

    def ack(self):
        return ('SB_ACK_' + self.nonce + '\n').encode()

    def test_fragmented_ready_ack_coalesced_binary_stdout_and_early_stderr(self):
        ready, ack = self.ready(), self.ack()
        stream = self.stream([(1, ready[:5]), (1, ready[5:]), (2, b'early\x00error'),
                              (1, ack[:7]), (1, ack[7:] + b'\x00\xfffirst'),
                              (1, b'last'), (2, b'late')])
        acknowledged = []
        stream.acknowledge_start(acknowledged.append)
        captured = stream.capture(None)
        self.assertEqual(captured.stdout, b'\x00\xfffirstlast')
        self.assertEqual(captured.stderr, b'early\x00errorlate')
        self.assertFalse(captured.stdout_truncated or captured.stderr_truncated)
        self.assertEqual(acknowledged, [self.identity])
        stream.connection.sock.sendall.assert_called_once_with(('SB_GO_' + self.nonce + '\n').encode())

    def test_each_output_channel_is_bounded_including_handshake_residual(self):
        with patch.object(engine, '_CAPTURE', 4):
            stream = self.stream([(1, self.ready()), (2, b'123456'),
                                  (1, self.ack() + b'abcdef'), (1, b'g'), (2, b'7')])
            stream.acknowledge_start(lambda _identity: None)
            captured = stream.capture(None)
        self.assertEqual((captured.stdout, captured.stderr), (b'abcd', b'1234'))
        self.assertTrue(captured.stdout_truncated and captured.stderr_truncated)

    def test_bad_pre_ready_stderr_marker_and_extra_data_never_grant_go(self):
        for frames in ([(2, b'error')], [(1, b'SB_READY_wrong\n')],
                       [(1, self.ready() + b'unexpected')]):
            with self.subTest(frames=frames):
                stream = self.stream(frames)
                acknowledged = Mock()
                with self.assertRaises(BaselineError):
                    stream.acknowledge_start(acknowledged)
                acknowledged.assert_not_called()
                stream.connection.sock.sendall.assert_not_called()

    def test_mismatched_ack_is_not_retried_by_hosted_engine(self):
        hosted = object.__new__(engine.HostedEngine)
        hosted.owner = object()
        hosted._execs = {self.identity: ('c' * 64, self.nonce, 30, float(time.monotonic() + 30))}
        hosted._started = set()
        hosted.kill = Mock()
        hosted._exec_mutex = threading.Lock()
        stream = self.stream([(1, self.ready()), (1, b'SB_ACK_wrong\n')])
        connection = stream.connection
        connection.request = Mock()
        connection.getresponse = Mock(return_value=stream.response)
        stream.response.status = 101
        acknowledged = Mock()
        with patch.object(engine, '_Connection', return_value=connection) as factory:
            for _ in range(2):
                with self.assertRaises(BaselineError):
                    hosted.start_exec(self.identity, acknowledged, require_authority=lambda: None)
        factory.assert_called_once()
        connection.request.assert_called_once()
        acknowledged.assert_called_once_with(self.identity)
        connection.sock.sendall.assert_called_once()
        hosted.kill.assert_called_once_with('c' * 64)

    def test_revocation_after_ready_read_or_during_acknowledgement_never_sends_go(self):
        for boundary in ('ready-read', 'acknowledgement'):
            with self.subTest(boundary=boundary):
                revoked = threading.Event()
                def authority():
                    if revoked.is_set():
                        raise BaselineError('baseline_target_fenced', 'original authority revoked')
                stream = self.stream([(1, self.ready()), (1, self.ack())],
                                     require_authority=authority)
                original = stream.response.fp.read
                def read(length):
                    block = original(length)
                    if boundary == 'ready-read' and block == self.ready():
                        revoked.set()
                    return block
                stream.response.fp.read = read
                acknowledge = Mock(side_effect=lambda _identity: revoked.set()
                                   if boundary == 'acknowledgement' else None)
                with self.assertRaises(BaselineError):
                    stream.acknowledge_start(acknowledge)
                stream.close()
                stream.connection.sock.sendall.assert_not_called()
                stream._abort.assert_not_called()

    def test_deadline_expiring_during_ready_read_never_sends_go(self):
        stream = self.stream([(1, self.ready()), (1, self.ack())])
        original = stream.response.fp.read
        clock = [time.monotonic()]
        def read(length):
            block = original(length)
            if block == self.ready():
                clock[0] = stream.deadline + 1
            return block
        stream.response.fp.read = read
        with patch.object(engine.time, 'monotonic', side_effect=lambda: clock[0]):
            with self.assertRaises(BaselineError):
                stream.acknowledge_start(Mock())
        stream.connection.sock.sendall.assert_not_called()

    def test_revocation_during_ack_or_output_aborts_once_without_cessation(self):
        for boundary in ('ack', 'output'):
            with self.subTest(boundary=boundary):
                revoked = threading.Event()
                def authority():
                    if revoked.is_set():
                        raise BaselineError('baseline_target_fenced', 'original authority revoked')
                stream = self.stream([(1, self.ready()), (1, self.ack()), (1, b'output')],
                                     require_authority=authority)
                original = stream.response.fp.read
                def read(length):
                    block = original(length)
                    if block == (self.ack() if boundary == 'ack' else b'output'):
                        revoked.set()
                    return block
                stream.response.fp.read = read
                with self.assertRaises(BaselineError):
                    stream.acknowledge_start(Mock())
                    stream.capture(None)
                stream.close()
                stream.close()
                stream._abort.assert_called_once()
                self.assertFalse(stream._ceased.is_set())
                self.assertEqual(stream.connection.sock.sendall.call_count, 1)

    def test_monitor_interrupts_blocked_output_or_stdin_and_cleans_up_once(self):
        for boundary in ('ack', 'output', 'stdin'):
            with self.subTest(boundary=boundary):
                revoked, blocked, interrupted, cleaned = (threading.Event() for _ in range(4))
                def authority():
                    if revoked.is_set():
                        raise BaselineError('baseline_target_fenced', 'original authority revoked')
                frames = [(1, self.ready())] if boundary == 'ack' else [(1, self.ready()), (1, self.ack())]
                stream = self.stream(frames, require_authority=authority, abort=Mock(side_effect=cleaned.set))
                original = stream.response.fp.read
                def read(length):
                    block = original(length)
                    if block == b'':
                        if boundary != 'stdin':
                            blocked.set()
                        if not interrupted.wait(0.8):
                            raise TimeoutError('synthetic blocking read was not interrupted')
                        raise OSError('synthetic socket shutdown')
                    return block
                stream.response.fp.read = read
                stream.connection.sock.shutdown.side_effect = lambda how: (
                    interrupted.set() if how == engine.socket.SHUT_RDWR else None)
                def send(block):
                    if block == b'payload':
                        blocked.set()
                        if not interrupted.wait(0.8):
                            raise TimeoutError('synthetic blocking send was not interrupted')
                        raise OSError('synthetic socket shutdown')
                stream.connection.sock.sendall.side_effect = send
                errors = []
                with tempfile.TemporaryFile() as stdin:
                    stdin.write(b'payload')
                    stdin.seek(0)
                    def run():
                        try:
                            stream.acknowledge_start(Mock())
                            stream.capture(stdin.fileno() if boundary == 'stdin' else None)
                        except BaseException as exc:
                            errors.append(exc)
                    actor = threading.Thread(target=run)
                    actor.start()
                    self.assertTrue(blocked.wait(0.8), boundary)
                    revoked.set()
                    actor.join(timeout=1)
                    self.assertTrue(cleaned.wait(0.8), 'supervisor did not clean up before caller close')
                    stream.close()
                    actor.join(timeout=1)
                self.assertFalse(actor.is_alive())
                self.assertTrue(errors)
                self.assertIsInstance(errors[0], (BaselineError, OSError))
                stream._abort.assert_called_once()
                self.assertFalse(stream._ceased.is_set())
                self.assertEqual(sum(call.args[0].startswith(b'SB_GO_')
                                     for call in stream.connection.sock.sendall.call_args_list), 1)

    def test_close_requires_fresh_terminal_observation_to_skip_cleanup(self):
        for ceased in (False, True):
            with self.subTest(ceased=ceased):
                stream = self.stream([(1, self.ready()), (1, self.ack())])
                stream.acknowledge_start(Mock())
                if ceased:
                    stream.acknowledge_cessation({'ID': self.identity, 'Running': False, 'ExitCode': 0})
                else:
                    with self.assertRaises(BaselineError):
                        stream.acknowledge_cessation({'ID': self.identity, 'Running': True, 'ExitCode': 0})
                stream.close()
                stream.close()
                self.assertEqual(stream._abort.call_count, 0 if ceased else 1)

    def test_database_readiness_requires_fixed_configured_healthy_observation(self):
        hosted = object.__new__(engine.HostedEngine)
        for configured, healthy, running, expected in ((True, True, True, True),
                (True, False, True, False), (True, True, False, False),
                (False, True, True, None)):
            with self.subTest(configured=configured, healthy=healthy, running=running):
                hosted.container = Mock(return_value={'service': 'db',
                    'database_health': {'configured': configured, 'ready': healthy},
                    'state': {'Running': running, 'Paused': False, 'Restarting': False, 'Dead': False}})
                if expected is None:
                    with self.assertRaises(BaselineError):
                        hosted.database_ready('c' * 64, 'db', timeout=0.5)
                else:
                    self.assertIs(hosted.database_ready('c' * 64, 'db', timeout=0.5), expected)
                hosted.container.assert_called_once_with('c' * 64, timeout=0.5)

    def test_database_health_configuration_is_exact_and_observation_is_read_only(self):
        hosted = object.__new__(engine.HostedEngine)
        hosted.compose_project = 'synthetic-project'
        for command, healthy, expected in ((['CMD', 'healthcheck.sh', '--connect', '--innodb_initialized'],
                                            'healthy', True),
                (['CMD', 'healthcheck.sh', '--connect', '--innodb_initialized'], 'starting', False),
                (['CMD-SHELL', 'healthcheck.sh --connect --innodb_initialized'], 'healthy', None),
                (['CMD', 'healthcheck.sh', '--connect'], 'healthy', None)):
            with self.subTest(command=command, healthy=healthy):
                hosted._json = Mock(return_value={'Id': 'c' * 64,
                    'Config': {'Labels': {'com.docker.compose.project': hosted.compose_project,
                                         'com.docker.compose.service': 'db'},
                               'Healthcheck': {'Test': command}},
                    'State': {'Running': True, 'Paused': False, 'Restarting': False, 'Dead': False,
                              'Health': {'Status': healthy}}, 'Mounts': []})
                if expected is None:
                    with self.assertRaises(BaselineError):
                        hosted.database_ready('c' * 64, 'db', timeout=0.5)
                else:
                    self.assertIs(hosted.database_ready('c' * 64, 'db', timeout=0.5), expected)
                hosted._json.assert_called_once_with('GET', '/containers/' + 'c' * 64 + '/json', timeout=0.5)

    def test_create_payload_pins_original_deadline_and_immediate_kill_timeout(self):
        hosted = object.__new__(engine.HostedEngine)
        hosted._execs = {}
        hosted._exec_mutex = threading.Lock()
        hosted.container = Mock(return_value={'state': {'Running': True}})
        hosted._json = Mock(return_value={'Id': self.identity})
        with patch.object(engine.time, 'monotonic', return_value=100.0):
            hosted.create_exec('c' * 64, ('trusted-command',), timeout=300, deadline=107.0)
        command = hosted._json.call_args.kwargs['payload']['Cmd']
        self.assertEqual(command[5], '107.0')
        self.assertEqual(hosted._execs[self.identity][-1], 107.0)
        self.assertIn('remaining=deadline-time.monotonic()', command[3])
        self.assertIn("['timeout','--signal=KILL','--',str(remaining),*args]", command[3])
        self.assertNotIn('kill-after', command[3])


class LoginPreservationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='baseline-login-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.root.chmod(0o700)
        self.fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, self.fd)
        self.declaration = LoginDeclaration('admin', 'web',
            '/var/www/html/wp-content/mu-plugins/sandbox-login.php', 300, '/')
        generated = render_autologin_mu_plugin('a' * 64, 'admin', 9223372036854775807)
        self.plugin = generated.replace("'SANDBOX_HOST_AUTOLOGIN_EXPIRES_AT', 9223372036854775807",
                                        "'SANDBOX_HOST_AUTOLOGIN_EXPIRES_AT', 1").encode()
        self.marker = 'sandbox_host_autologin_' + 'a' * 40
        self.other = 'sandbox_host_autologin_' + 'b' * 40
        self.current_plugin = self.plugin
        self.consumed = [[self.marker, 12]]
        self.pool = [['a' * 64, 'admin', 1, 301]]
        self.events = []
        self.authority = Mock()

    def execute(self, argv, stdin):
        self.events.append(argv)
        if argv[0] == '/usr/bin/python3':
            if argv[-2] == 'overlay':
                value = json.loads(stdin)['plugin']
                self.current_plugin = None if value is None else base64.b64decode(value)
            value = None if self.current_plugin is None else base64.b64encode(self.current_plugin).decode()
            return json.dumps({'plugin': value}).encode()
        if stdin is not None:
            if 'baseline pooled login safety' in argv[-1]:
                self.pool = json.loads(stdin)['pool']
                return json.dumps({'pool': self.pool}).encode()
            merged = dict(self.consumed)
            merged.update(json.loads(stdin)['consumed'])
            self.consumed = sorted(merged.items())
        return json.dumps({'pool': self.pool} if 'baseline pooled login safety' in argv[-1]
                          else {'consumed': self.consumed}).encode()

    def capture(self, **kwargs):
        return login_state.capture_current(self.declaration, execute=kwargs.get('execute', self.execute),
                                          require_authority=self.authority)

    def overlay(self, state, **kwargs):
        return login_state.overlay_current(self.declaration, state,
            execute=kwargs.get('execute', self.execute), require_authority=self.authority)

    def test_expired_generated_plugin_round_trip_and_consumption_union(self):
        state = self.capture()
        login_state.persist(state, self.fd, require_authority=self.authority)
        self.assertEqual((self.root / 'login.json').stat().st_mode & 0o777, 0o600)
        preserved = login_state.load(self.fd, require_authority=self.authority)
        self.assertEqual(preserved, state)
        self.current_plugin = None
        self.consumed = [[self.other, 20], [self.marker, 1]]
        self.pool = [['b' * 64, 'admin', 1, 301]]
        self.overlay(preserved)
        self.assertEqual(self.current_plugin, self.plugin)
        if preserved.pool is None:
            self.assertEqual(dict(self.consumed), {self.marker: 12, self.other: 20})
        else:
            self.assertEqual(tuple(tuple(row) for row in self.pool), preserved.pool)
            self.assertEqual([row[0] for row in self.pool], ['a' * 64])
        self.assertGreater(self.authority.call_count, 10)

    def test_absent_current_file_removes_stale_restored_plugin(self):
        self.current_plugin = None
        state = self.capture()
        self.current_plugin = self.plugin
        self.overlay(state)
        self.assertIsNone(self.current_plugin)
        if state.pool is not None:
            self.assertEqual(self.pool, [])

    def test_consumed_or_revoked_pool_hashes_are_removed_from_restored_database(self):
        if login_state._pool_plugin() is None:
            self.skipTest('requires integrated 088 generated pool handler')
        self.pool = []
        state = self.capture()
        self.assertEqual(state.pool, ())
        self.pool = [['a' * 64, 'admin', 1, 301]]
        self.overlay(state)
        self.assertEqual(self.pool, [])

    def test_pool_overlay_reread_must_equal_original_remaining_hashes(self):
        if login_state._pool_plugin() is None:
            self.skipTest('requires integrated 088 generated pool handler')
        state = self.capture()
        def lose_authority(argv, stdin):
            if argv[0] == 'wp' and 'baseline pooled login safety' in argv[-1]:
                return b'{"pool":[]}'
            return self.execute(argv, stdin)
        with self.assertRaises(BaselineError):
            self.overlay(state, execute=lose_authority)

    def test_unknown_plugin_and_malformed_record_names_types_duplicates_refused(self):
        for plugin in (b'<?php evil();', self.plugin + b'\n', 'not bytes'):
            with self.subTest(plugin=type(plugin).__name__):
                self.current_plugin = plugin
                with self.assertRaises((BaselineError, TypeError)):
                    self.capture()
        self.current_plugin = self.plugin
        if login_state._pool_plugin() is not None:
            for pool in ([[ 'bad', 'admin', 1, 301 ]], [['a' * 64, 'other-user', 1, 301]],
                         [['a' * 64, 'admin', True, 301]], [['a' * 64, 'admin', 1, 3602]],
                         [['a' * 64, 'admin', 1, 301]] * 2):
                with self.subTest(pool=pool), self.assertRaises(BaselineError):
                    self.pool = pool
                    self.capture()
            return
        for consumed in ([[self.marker, True]], [[self.marker, -1]], [['unknown', 1]],
                         [[self.marker, 1], [self.marker, 2]], {'invalid': 1}):
            with self.subTest(consumed=consumed):
                self.consumed = consumed
                with self.assertRaises(BaselineError):
                    self.capture()

    def test_duplicate_json_fields_and_unknown_capture_fields_refused(self):
        for payload in (b'{"plugin":null,"plugin":null}', b'{"plugin":null,"extra":1}', b'[]', b'bad'):
            with self.subTest(payload=payload), self.assertRaises(BaselineError):
                self.capture(execute=lambda _argv, _stdin: payload)

    def test_unsafe_private_file_mode_and_symlink_refused(self):
        state = self.capture()
        login_state.persist(state, self.fd, require_authority=self.authority)
        path = self.root / 'login.json'
        path.chmod(0o644)
        with self.assertRaises(BaselineError):
            login_state.load(self.fd, require_authority=self.authority)
        path.chmod(0o600)
        original = self.root / 'original'
        path.rename(original)
        path.symlink_to(original)
        with self.assertRaises(BaselineError):
            login_state.load(self.fd, require_authority=self.authority)
        with self.assertRaises(BaselineError):
            login_state.persist(state, self.fd, require_authority=self.authority)
        self.assertTrue(original.exists())

    def test_final_reread_failure_and_missing_consumed_marker_remain_errors(self):
        state = self.capture()
        calls = []
        def fail_reread(argv, stdin):
            calls.append(argv)
            if len(calls) == 3:
                raise OSError('synthetic reread failure')
            return self.execute(argv, stdin)
        with self.assertRaises(BaselineError):
            self.overlay(state, execute=fail_reread)
        self.assertEqual(len(calls), 3)
        def lose_markers(argv, stdin):
            if argv[0] == 'wp':
                return b'{"consumed":[]}'
            return self.execute(argv, stdin)
        with self.assertRaises(BaselineError):
            self.overlay(state, execute=lose_markers)

    def test_fixed_file_program_removes_stale_file_and_refuses_symlink(self):
        # Only the fixed root is substituted. The actual program handles all IO.
        fixture = self.root / 'wp'
        plugins = fixture / 'wp-content' / 'mu-plugins'
        plugins.mkdir(parents=True)
        path = plugins / 'sandbox-login.php'
        path.write_bytes(self.plugin)
        program = login_state._FILE_SCRIPT.replace("'/var/www/html'", repr(str(fixture)), 1)
        def invoke(mode, payload=None):
            return run_test_process((sys.executable, '-I', '-c', program, mode, path.name),
                env={'HOME': str(self.root / 'absent-home')}, input=payload,
                capture_output=True, timeout=10)
        removed = invoke('overlay', b'{"plugin":null}')
        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertEqual(json.loads(removed.stdout), {'plugin': None})
        self.assertFalse(path.exists())
        outside = self.root / 'outside'
        outside.write_bytes(b'unchanged')
        path.symlink_to(outside)
        refused = invoke('overlay', b'{"plugin":null}')
        self.assertNotEqual(refused.returncode, 0)
        self.assertEqual(outside.read_bytes(), b'unchanged')
        self.assertTrue(path.is_symlink())


class OwnerFixture(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='baseline-owner-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.owner = OwnerLocal('a' * 24, os.geteuid(), self.root, 'b' * 24,
                               LocalHostingPolicy('caddy', '127.0.0.1', '/synthetic-engine.sock'))
        self.target = target()
        self.request = BaselineRequest('local', self.owner.identity, None, self.target.name,
            self.target.project, self.target.environment, self.target.incarnation,
            self.target.copy_id, 'snapshot', 'initial', 'snapshot-1')
        self.context = {'request_id': self.request.request_id, 'job_id': 'job-1',
                        'source_commit': self.target.source_revision}
        self.evidence = {'state': 'known', 'job': {'deadline_seconds': 300,
            'request_id': self.request.request_id, 'lifecycle': 'running', 'finished_at': None,
            'request_digest': 'digest', 'started_at': datetime.now(timezone.utc).isoformat()},
            'submitted': {'deadline_seconds': 300}}
        for name, kwargs in (
            ('sandbox.hosting.baselines.operations.require_current', {}),
            ('sandbox.hosting.baselines.repository.require_current', {}),
            ('sandbox.delivery.admission.validate_durable_context', {'side_effect': lambda *a, **k: copy.deepcopy(self.context)}),
            ('sandbox.jobs.owner_evidence.read_owner_job_evidence', {'side_effect': lambda *a, **k: copy.deepcopy(self.evidence)})):
            patcher = patch(name, **kwargs)
            value = patcher.start()
            self.addCleanup(patcher.stop)
            if name.endswith('read_owner_job_evidence'):
                self.read_evidence = value

    def operation(self):
        return operations.OwnerJobOperation.from_current_job(self.owner, self.request,
            self.target, source_root=self.root)


class OwnerJobOperationTests(OwnerFixture):
    def test_factory_uses_deadline_projection_then_payloadfree_recheck(self):
        operation = self.operation()
        self.assertEqual(operation.source_root, self.root.resolve())
        self.assertEqual(self.read_evidence.call_args_list[0].kwargs, {'include_deadline': True})
        self.assertEqual(self.read_evidence.call_args_list[1].kwargs, {})
        operation.require()

    def test_arbitrary_caller_key_cannot_construct_admission(self):
        with self.assertRaises(BaselineError):
            operations.OwnerJobOperation(self.owner, self.request, 'job-1', self.root,
                self.target.source_revision, 'digest', float('inf'), object())

    def test_cancellation_digest_and_source_changes_revoke_admission(self):
        operation = self.operation()
        original = copy.deepcopy(self.evidence)
        for change in ({'lifecycle': 'cancelled'}, {'finished_at': 'now'}, {'request_digest': 'changed'}):
            with self.subTest(change=change):
                self.evidence = copy.deepcopy(original)
                self.evidence['job'].update(change)
                with self.assertRaises(BaselineError):
                    operation.require()
        self.evidence = original
        self.context['source_commit'] = 'f' * 40
        with self.assertRaises(BaselineError):
            operation.require()
        with self.assertRaises(BaselineError):
            self.operation()

    def test_elapsed_monotonic_deadline_cannot_be_extended_by_new_wall_clock_evidence(self):
        with patch.object(operations.time, 'monotonic', return_value=100):
            operation = self.operation()
        self.evidence['job']['started_at'] = datetime.now(timezone.utc).isoformat()
        with patch.object(operations.time, 'monotonic', return_value=401):
            with self.assertRaises(BaselineError):
                operation.require()

    def test_missing_invalid_mismatched_or_expired_duration_refused(self):
        original = copy.deepcopy(self.evidence)
        for duration, submitted in ((None, None), (True, True), (0, 0), (86401, 86401), (300, 301)):
            with self.subTest(duration=duration, submitted=submitted):
                self.evidence = copy.deepcopy(original)
                self.evidence['job']['deadline_seconds'] = duration
                self.evidence['submitted']['deadline_seconds'] = submitted
                with self.assertRaises(BaselineError):
                    self.operation()
        self.evidence = original
        self.evidence['job']['started_at'] = '2000-01-01T00:00:00Z'
        with self.assertRaises(BaselineError):
            self.operation()


class ServiceOrchestrationTests(OwnerFixture):
    def setUp(self):
        super().setUp()
        self.target = replace(self.target, autologin=LoginDeclaration('admin', 'web',
            '/var/www/html/wp-content/mu-plugins/sandbox-login.php', 300, '/'))
        canonical = CanonicalTarget.for_owner(self.owner, self.target.project, self.target.environment)
        self.repository = BaselineRepository(self.owner, canonical, self.target.incarnation)
        self.gate = BaselineGate(self.repository)
        self.gate.__enter__()
        self.addCleanup(self.gate.__exit__, None, None, None)
        token = self.gate.claim_writer('apply', 'initial')
        self.gate.quiesce(token)
        self.gate.finish(token, success=True)
        self.runtime = FakeEngine(self.target)
        for row in self.runtime.rows.values():
            row['host_config']['PortBindings'] = (
                {'80/tcp': [{'HostIp': '127.0.0.1', 'HostPort': str(self.target.loopback_port)}]}
                if row['service'] == self.target.capability.wordpress_service else {})
        self.runtime.target = canonical
        self.targets = SimpleNamespace(owner=self.owner, validate=Mock(),
                                       require=Mock(return_value=self.target))
        self.ownership = SimpleNamespace(target=canonical, require=Mock())
        self.storage = SimpleNamespace(capture=Mock(), inspect=Mock(), restore=Mock(), ready=Mock(return_value=True))
        self.storage.bind = Mock()
        self.storage.bind.return_value = self.storage
        self.service = service.BaselineService(self.targets, self.target, self.gate,
                                              self.runtime, self.ownership, self.storage)
        self.guard = json.dumps({'ok': True, 'installed': True, 'active': True,
                                'configured': True, 'policy_digest': 'f' * 64}).encode()
        self.service._execute = Mock(return_value=self.guard)

    def archive(self):
        # A real inspected archive supplies a valid manifest to the storage port.
        db, wp = self.root / 'archive-db', self.root / 'archive-wp'
        db.mkdir()
        (wp / 'wp-content').mkdir(parents=True)
        (db / 'pages').write_bytes(b'synthetic database')
        (wp / 'wp-config.php').write_bytes(b'synthetic config')
        descriptors = [os.open(path, os.O_RDONLY | os.O_DIRECTORY) for path in (db, wp)]
        archive = os.open(self.root / 'fixture-archive', os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            return worker.capture(*descriptors, archive)
        finally:
            os.close(archive)
            for fd in descriptors:
                os.close(fd)

    def test_missing_login_declaration_refuses_before_admission_and_effects(self):
        self.target = replace(self.target, autologin=None)
        self.service.target = self.target
        before = self.repository.read_authority()
        with self.assertRaises(BaselineError) as caught:
            self.service.run(self.request, self.operation())
        self.assertEqual(caught.exception.code, 'baseline_unsupported')
        self.assertEqual(self.repository.read_authority(), before)
        self.assertEqual(self.service.status(self.request.request_id)['state'], 'missing')
        self.assertEqual(self.runtime.events, [])
        self.service._execute.assert_not_called()
        self.storage.capture.assert_not_called()
        self.ownership.require.assert_not_called()

    def test_successful_snapshot_then_reset_preserves_login_and_publishes_release(self):
        if sys.platform != 'linux':
            # The held single-writer fixture can publish create-only metadata.
            # This substitutes the Linux-only renameat2 port, not its atomicity
            # or any installed production storage capability.
            def fixture_rename(parent, temporary, name):
                try:
                    os.stat(name, dir_fd=parent, follow_symlinks=False)
                except FileNotFoundError:
                    os.rename(temporary, name, src_dir_fd=parent, dst_dir_fd=parent)
                    return
                raise BaselineError('baseline_exists', 'fixture name already exists')
            publication = patch('sandbox.hosting.baselines.repository._rename_new',
                                side_effect=fixture_rename)
            publication.start()
            self.addCleanup(publication.stop)
        manifest = self.archive()
        observations = iter((False, False, True, False, False, True))
        original_ready = self.runtime.database_ready
        def database_ready(*args, **kwargs):
            original_ready(*args, **kwargs)
            return next(observations)
        self.runtime.database_ready = database_ready
        sleeper = patch('sandbox.hosting.baselines.wordpress.time.sleep')
        sleeper.start()
        self.addCleanup(sleeper.stop)
        consumed = [['sandbox_host_autologin_' + 'a' * 40, 123]]
        phases = []
        def execute(operation, token, argv, stdin=None):
            self.service._require(operation, token)
            if argv[0] == '/usr/bin/python3':
                phases.append('login-' + argv[-2])
                if argv[-2] == 'overlay':
                    self.assertEqual(json.loads(stdin), {'plugin': None})
                    self.assertEqual([e[:2] for e in self.runtime.events if e[0] != 'database-ready'][-2:],
                                     [('start', 'db'), ('start', 'web')])
                return b'{"plugin":null}'
            if argv[0] == 'wp':
                if 'baseline pooled login safety' in argv[-1]:
                    if stdin is not None:
                        self.assertEqual(json.loads(stdin), {'pool': []})
                    return b'{"pool":[]}'
                if stdin is not None:
                    self.assertEqual(json.loads(stdin), {'consumed': consumed})
                return json.dumps({'consumed': consumed}).encode()
            phases.append('guard')
            return self.guard
        self.service._execute.side_effect = execute
        def capture(bundle, layout, *, require_authority):
            require_authority()
            self.assertEqual([e[:2] for e in self.runtime.events], [('stop', 'web'), ('stop', 'db')])
            phases.append('capture')
            return manifest
        def inspect(bundle, layout, *, require_authority):
            require_authority()
            phases.append('inspect')
            return manifest
        def restore(bundle, layout, archive, *, require_authority):
            require_authority()
            self.assertEqual(archive, manifest)
            self.assertEqual([e[:2] for e in self.runtime.events], [('stop', 'web'), ('stop', 'db')])
            with self.repository.bundle(self.repository.bundle_key(self.request)) as fd:
                preserved = login_state.load(fd, require_authority=require_authority)
            self.assertEqual(preserved.consumed, () if preserved.pool is not None
                             else tuple(tuple(row) for row in consumed))
            phases.append('restore')
        def ready(target, layout, *, require_authority):
            require_authority()
            self.assertEqual([e[:2] for e in self.runtime.events if e[0] != 'database-ready'][-2:], [('start', 'db'), ('start', 'web')])
            phases.append('ready')
            return True
        self.storage.capture.side_effect = capture
        self.storage.inspect.side_effect = inspect
        self.storage.restore.side_effect = restore
        self.storage.ready.side_effect = ready
        snapshot = self.service.run(self.request, self.operation())
        self.storage.bind.assert_called_once()
        self.assertEqual(snapshot['state'], 'complete')
        self.assertFalse(snapshot['fenced'])
        saved = self.repository.snapshot('initial')
        self.assertEqual(saved['archive_sha256'], manifest.archive_sha256)
        self.assertEqual(phases, ['guard', 'capture', 'guard', 'ready'])
        self.runtime.events.clear()
        phases.clear()
        self.request = replace(self.request, action='reset', request_id='reset-success')
        self.context['request_id'] = self.request.request_id
        self.evidence['job']['request_id'] = self.request.request_id
        reset = self.service.run(self.request, self.operation(), confirm=True)
        self.assertEqual(self.storage.bind.call_count, 2)
        self.assertEqual(reset['state'], 'complete')
        self.assertFalse(reset['fenced'])
        self.assertEqual(self.repository.snapshot('initial'), saved)
        self.assertEqual(phases, ['guard', 'login-read', 'inspect', 'restore', 'login-overlay',
                                 'login-read', 'guard', 'ready'])
        self.assertEqual([e[:2] for e in self.runtime.events],
                         [('stop', 'web'), ('stop', 'db'), ('start', 'db'),
                          ('database-ready', 'db'), ('database-ready', 'db'),
                          ('database-ready', 'db'), ('start', 'web')])
        with self.gate.ingress_request():
            pass

    def test_database_readiness_failure_retains_fence_before_dependents_or_guard(self):
        self.storage.capture.return_value = self.archive()
        def timeout(identity, database, *, timeout):
            self.runtime.events.append(('database-ready', database))
            raise BaselineError('baseline_database_unready', 'synthetic readiness deadline expired')
        self.runtime.database_ready = timeout
        with self.assertRaises(BaselineError):
            self.service.run(self.request, self.operation())
        self.assertEqual([e[:2] for e in self.runtime.events],
                         [('stop', 'web'), ('stop', 'db'), ('start', 'db'), ('database-ready', 'db')])
        self.service._execute.assert_called_once()
        self.storage.ready.assert_not_called()
        self.assertTrue(self.gate.safety()['fenced'])
        self.assertEqual(self.repository.read_authority()['active']['state'], 'uncertain')

    def test_authority_revoked_by_database_observation_retains_fence(self):
        self.storage.capture.return_value = self.archive()
        def observe(identity, database, *, timeout):
            self.runtime.events.append(('database-ready', database))
            self.evidence['job']['lifecycle'] = 'cancelled'
            return True
        self.runtime.database_ready = observe
        with self.assertRaises(BaselineError):
            self.service.run(self.request, self.operation())
        self.assertFalse(any(e[:2] == ('start', 'web') for e in self.runtime.events))
        self.service._execute.assert_called_once()
        self.storage.ready.assert_not_called()
        self.assertTrue(self.gate.safety()['fenced'])
        self.assertEqual(self.repository.read_authority()['active']['state'], 'uncertain')

    def test_status_maps_reset_operation_and_never_executes_or_releases(self):
        request = replace(self.request, action='reset', request_id='reset-1')
        self.gate.admit(request, capability_digest=self.target.capability_digest,
            authority_digest=self.owner.authority_digest.removeprefix('sha256:'), job_id='job-1')
        before = self.repository.read_authority()
        result = self.service.status(request.request_id)
        self.assertEqual((result['action'], result['operation']), ('baseline-status', 'reset'))
        self.assertTrue(result['fenced'])
        self.assertEqual(self.repository.read_authority(), before)
        self.service._execute.assert_not_called()
        self.ownership.require.assert_not_called()

    def test_retained_replay_after_expiry_preserves_current_quarantine_without_effects(self):
        operation = self.operation()
        admitted = self.gate.admit(self.request, capability_digest=self.target.capability_digest,
            authority_digest=self.owner.authority_digest.removeprefix('sha256:'), job_id=operation.job_id)
        self.gate.quiesce(admitted['token'])
        self.gate.finish(admitted['token'], success=True)
        self.gate.quiesce(self.gate.claim_writer('exec', 'later-writer'))
        before = self.repository.read_authority()
        with patch.object(operations.time, 'monotonic', return_value=operation._deadline + 1):
            result = self.service.run(self.request, operation)
        self.assertTrue(result['replayed'] and result['fenced'])
        self.assertEqual(result['state'], 'complete')
        self.assertEqual(self.repository.read_authority(), before)
        self.assertEqual(self.runtime.events, [])
        self.service._execute.assert_not_called()
        self.storage.capture.assert_not_called()

    def test_guard_failure_precedes_storage_and_writer_stop_and_keeps_fence(self):
        self.service._execute.return_value = b'{"ok":false}'
        with self.assertRaises(BaselineError):
            self.service.run(self.request, self.operation())
        self.assertEqual(self.runtime.events, [])
        self.storage.capture.assert_not_called()
        self.assertTrue(self.gate.safety()['fenced'])
        self.assertEqual(self.service.status(self.request.request_id)['state'], 'uncertain')

    def test_readiness_failure_after_restart_retains_durable_fence(self):
        manifest = self.archive()
        self.storage.capture.return_value = manifest
        self.storage.ready.return_value = False
        with self.assertRaises(BaselineError):
            self.service.run(self.request, self.operation())
        self.assertEqual([event[:2] for event in self.runtime.events],
                         [('stop', 'web'), ('stop', 'db'), ('start', 'db'),
                          ('database-ready', 'db'), ('start', 'web')])
        self.assertTrue(self.gate.safety()['fenced'])
        self.assertIsNone(self.repository.snapshot('initial'))
        self.assertEqual(self.repository.read_authority()['active']['state'], 'uncertain')

    def test_non_loopback_wordpress_port_binding_refuses_before_storage_or_writer_stop(self):
        web = next(row for row in self.runtime.rows.values() if row['service'] == 'web')
        web['host_config']['PortBindings']['80/tcp'][0]['HostIp'] = '0.0.0.0'
        with self.assertRaises(BaselineError):
            self.service.run(self.request, self.operation())
        self.assertEqual(self.runtime.events, [])
        self.storage.capture.assert_not_called()
        self.assertTrue(self.gate.safety()['fenced'])

    def test_restore_failure_occurs_after_private_login_preservation_and_writer_stop(self):
        self.request = replace(self.request, action='reset')
        declaration = LoginDeclaration('admin', 'web',
            '/var/www/html/wp-content/mu-plugins/sandbox-login.php', 300, '/')
        self.target = replace(self.target, autologin=declaration)
        self.service.target = self.target
        self.targets.require.return_value = self.target
        manifest = self.archive()
        layout = service.inspect_layout(self.runtime, self.target)
        original_key = 'bundle-' + '0' * 64
        with self.repository.bundle(original_key, create=True):
            pass
        saved = {'schema_version': 1, 'target': self.repository.target.key,
            'incarnation': self.target.incarnation, 'capability': self.target.capability_digest,
            'layout': layout.as_mapping(), 'bundle': original_key,
            'archive_bytes': manifest.archive_bytes, 'archive_sha256': manifest.archive_sha256,
            'guard_digest': 'f' * 64}
        self.repository.snapshot = Mock(return_value=saved)
        self.storage.inspect.return_value = manifest
        def execute(_operation, _token, argv, stdin=None):
            if argv[0] == '/usr/bin/python3':
                return b'{"plugin":null}'
            if argv[0] == 'wp':
                if 'baseline pooled login safety' in argv[-1]:
                    return b'{"pool":[]}'
                return b'{"consumed":[]}'
            return self.guard
        self.service._execute.side_effect = execute
        def restore(*args, require_authority):
            require_authority()
            self.assertEqual([event[:2] for event in self.runtime.events], [('stop', 'web'), ('stop', 'db')])
            with self.repository.bundle(self.repository.bundle_key(self.request)) as fd:
                state = login_state.load(fd, require_authority=require_authority)
            self.assertIsNone(state.plugin)
            raise OSError('synthetic restore failure')
        self.storage.restore.side_effect = restore
        with self.assertRaises(BaselineError):
            self.service.run(self.request, self.operation(), confirm=True)
        self.storage.restore.assert_called_once()
        self.storage.ready.assert_not_called()
        self.assertFalse(any(event[0] == 'start' for event in self.runtime.events))
        self.assertTrue(self.gate.safety()['fenced'])
        self.assertEqual(self.repository.read_authority()['active']['state'], 'uncertain')

    def test_capture_failure_never_restarts_stopped_writers(self):
        self.storage.capture.side_effect = OSError('synthetic storage failure')
        with self.assertRaises(BaselineError):
            self.service.run(self.request, self.operation())
        self.assertEqual([event[:2] for event in self.runtime.events], [('stop', 'web'), ('stop', 'db')])
        self.storage.ready.assert_not_called()
        self.assertTrue(self.gate.safety()['fenced'])

    def test_final_authority_publication_failure_cannot_release_ingress(self):
        self.storage.capture.return_value = self.archive()
        # Snapshot publication itself is a private port here; final authority IO is real.
        self.repository.publish_snapshot = Mock()
        commit = self.repository.commit_authority
        def fail_release(document):
            if document['released']:
                raise OSError('synthetic final fsync failure')
            return commit(document)
        with patch.object(self.repository, 'commit_authority', side_effect=fail_release):
            with self.assertRaises(BaselineError):
                self.service.run(self.request, self.operation())
        self.repository.publish_snapshot.assert_called_once()
        self.assertTrue(self.gate.safety()['fenced'])
        self.assertFalse(self.repository.read_authority()['released'])
        with self.assertRaises(BaselineError):
            with self.gate.ingress_request():
                self.fail('failed publication admitted ingress')
