"""Job-start capability discovery: retry only transient pre-acceptance probes.

Feedback dc18296a: one probe hiccup failed `job-start` with a message that
named an identity change, so a caller could not tell whether a retry was safe.
"""
import copy
import json
import subprocess
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from types import SimpleNamespace
from unittest import mock

from sandbox.remote_runtime import execution_capabilities as ec
from sandbox.remote_runtime.execution_capabilities import (
    ExecutionCapabilityUnavailable, adopt_execution_capabilities)
from sandbox.transports.remote_jobs import (
    RemoteJobTransport, RemoteJobTransportError, RemoteSshTimeout)

RECORD = {'joined': True, 'provisioned': True, 'control_transport': 'tailscale',
          'control_identity': {'schema_version': 1, 'target_identity': 'c' * 24},
          'mcp_service': {'ownership_marker': 'a' * 24, 'runtime_revision': 'b' * 24},
          'capabilities': ['job.acceptance-receipt.v1', 'job.exec', 'job.execution-policy.v1',
                           'job.server-cli.v1']}
OBSERVED = {'ok': True, 'schema_version': 1, 'target_identity': 'c' * 24,
            'ownership_marker': 'a' * 24, 'runtime_revision': 'b' * 24,
            'capabilities': ['job.exec', 'job.execution-policy.v1', 'job.acceptance-receipt.v1',
                             'job.server-cli.v1']}


def connection_dropped():
    error = RemoteJobTransportError('remote job transport runner failed')
    error.connection_failed = True
    return error


def remote_refused(code):
    error = RemoteJobTransportError('remote job control operation failed: refused')
    error.remote_code = code
    return error


class ProbeRetryTest(unittest.TestCase):
    def setUp(self):
        self.sleep = mock.patch.object(ec, '_sleep').start()
        self.writer = mock.patch('sandbox.core._remote.put_remote').start()
        self.addCleanup(mock.patch.stopall)

    def adopt(self, *responses, observed=OBSERVED):
        request = mock.Mock(side_effect=list(responses) + [observed])
        return request, adopt_execution_capabilities('box', copy.deepcopy(RECORD), request)

    def refuse(self, *responses):
        request = mock.Mock(side_effect=list(responses))
        with self.assertRaises(ExecutionCapabilityUnavailable) as failure:
            adopt_execution_capabilities('box', copy.deepcopy(RECORD), request)
        return request, failure.exception

    def test_transient_failure_then_success_is_transparent(self):
        for transient in (connection_dropped(), RemoteSshTimeout('timed out'),
                          subprocess.TimeoutExpired(['ssh'], 15), ConnectionResetError()):
            with self.subTest(transient=type(transient).__name__):
                self.sleep.reset_mock()
                request, adopted = self.adopt(transient)
                self.assertEqual(adopted['capabilities'], RECORD['capabilities'])
                self.assertEqual(request.call_count, 2)
                self.sleep.assert_called_once_with(0.5)

    def test_repeated_transient_failures_are_bounded_and_say_retry_is_safe(self):
        request, error = self.refuse(connection_dropped(), RemoteSshTimeout('t'),
                                     connection_dropped(), AssertionError('fourth probe'))
        self.assertEqual(request.call_count, 3)
        self.assertEqual([call.args[0] for call in self.sleep.call_args_list], [0.5, 1.5])
        self.assertEqual(error.code, 'remote_execution_capability_unavailable')
        self.assertEqual((error.reason, error.retryable), ('probe_transient', True))
        message = str(error)
        self.assertIn('failed transiently', message)
        self.assertIn('no job was submitted, so retrying is safe', message)
        self.assertNotIn('identity', message)
        self.writer.assert_not_called()

    def test_identity_mismatch_is_never_retried(self):
        for field in ('ownership_marker', 'runtime_revision', 'target_identity'):
            for value in ('d' * 24, None):
                with self.subTest(field=field, value=value):
                    self.sleep.reset_mock()
                    request, error = self.refuse({**OBSERVED, field: value}, OBSERVED)
                    self.assertEqual(request.call_count, 1)
                    self.sleep.assert_not_called()
                    self.assertEqual(error.code, 'remote_execution_capability_unavailable')
                    self.assertEqual((error.reason, error.retryable), ('identity_changed', False))
                    self.assertIn('identity changed', str(error))
                    self.assertIn(field, str(error))
                    self.assertIn('Do not retry blindly', str(error))
                    self.assertNotIn('retrying is safe', str(error))
        self.writer.assert_not_called()

    def test_refusals_and_missing_contracts_are_never_retried(self):
        cases = (
            (remote_refused('server_cli_capability_unavailable'), 'probe_refused',
             'remote_execution_capability_unavailable'),
            (RuntimeError('old CLI'), 'capability_missing', 'remote_execution_capability_unavailable'),
            ({**OBSERVED, 'capabilities': ['job.exec']}, 'capability_missing',
             'remote_execution_capability_unavailable'),
            ({**OBSERVED, 'schema_version': 2}, 'capability_missing',
             'remote_execution_capability_unavailable'),
        )
        for response, reason, code in cases:
            with self.subTest(reason=reason, response=repr(response)[:40]):
                self.sleep.reset_mock()
                request, error = self.refuse(response, OBSERVED)
                self.assertEqual(request.call_count, 1)
                self.sleep.assert_not_called()
                self.assertEqual((error.code, error.reason, error.retryable), (code, reason, False))
                self.assertNotIn('retrying is safe', str(error))

    def test_tailnet_ssh_refusal_keeps_its_code_and_is_not_retried(self):
        for code in ('tailnet_ssh_denied', 'tailnet_ssh_check_required'):
            with self.subTest(code=code):
                denied = RemoteJobTransportError('tailnet ssh refused')
                denied.code = code
                request, error = self.refuse(denied, OBSERVED)
                self.assertEqual(request.call_count, 1)
                self.assertEqual((error.code, error.reason, error.retryable), (code, 'probe_refused', False))

    def test_invalid_local_record_is_its_own_reason(self):
        record = copy.deepcopy(RECORD)
        record['mcp_service']['ownership_marker'] = 'not-hex'
        with self.assertRaises(ExecutionCapabilityUnavailable) as failure:
            adopt_execution_capabilities('box', record, mock.Mock(return_value=OBSERVED))
        self.assertEqual((failure.exception.reason, failure.exception.retryable), ('record_invalid', False))

    def test_legacy_message_only_construction_keeps_its_meaning(self):
        self.assertTrue(ExecutionCapabilityUnavailable(
            'installed job capability discovery is unavailable').retryable)
        self.assertEqual(ExecutionCapabilityUnavailable(
            'installed job service identity changed').reason, 'identity_changed')
        self.assertFalse(ExecutionCapabilityUnavailable('not installed').retryable)
        with self.assertRaises(ValueError):
            ExecutionCapabilityUnavailable('x', reason='other')


class TransportConnectionFailureTest(unittest.TestCase):
    """The real transport marks only no-answer failures as connection failures."""

    def transport(self, ssh_run):
        return RemoteJobTransport(deploy=mock.Mock(), ssh_run=ssh_run,
                                  remote_lookup=lambda name: {'provisioned': True},
                                  remote_sb_path=lambda remote: '/remote/sb')

    def test_ssh_exit_255_and_runner_errors_are_connection_failures(self):
        for ssh_run in (mock.Mock(return_value=SimpleNamespace(returncode=255, stdout='', stderr='reset')),
                        mock.Mock(side_effect=OSError('broken pipe'))):
            with self.subTest(ssh_run=ssh_run), self.assertRaises(RemoteJobTransportError) as failure:
                self.transport(ssh_run).control('box', ['job-capabilities'], timeout=15)
            self.assertTrue(failure.exception.connection_failed)

    def test_a_typed_remote_answer_or_old_cli_is_not_a_connection_failure(self):
        typed = json.dumps({'ok': False, 'code': 'server_cli_capability_unavailable'})
        for result in (SimpleNamespace(returncode=1, stdout=typed, stderr=''),
                       SimpleNamespace(returncode=2, stdout='', stderr='unrecognized arguments')):
            with self.subTest(code=result.returncode), self.assertRaises(RemoteJobTransportError) as failure:
                self.transport(mock.Mock(return_value=result)).control('box', ['job-capabilities'])
            self.assertFalse(failure.exception.connection_failed)

    def test_execution_remote_retries_through_a_dropped_connection(self):
        good = SimpleNamespace(returncode=0, stdout=json.dumps(OBSERVED), stderr='')
        ssh_run = mock.Mock(side_effect=[OSError('connection reset'), good])
        record = {**copy.deepcopy(RECORD),
                  'capabilities': [*RECORD['capabilities'], 'job.source-content.v1']}
        observed = {**OBSERVED, 'capabilities': [*OBSERVED['capabilities'], 'job.source-content.v1']}
        good.stdout = json.dumps(observed)
        transport = RemoteJobTransport(deploy=mock.Mock(), ssh_run=ssh_run,
                                       remote_lookup=lambda name: record,
                                       remote_sb_path=lambda remote: '/remote/sb')
        with mock.patch.object(ec, '_sleep') as sleep, \
                mock.patch('sandbox.core._remote.put_remote', side_effect=AssertionError('no write')):
            remote = transport._execution_remote('box')
        self.assertEqual(remote['capabilities'], record['capabilities'])
        self.assertEqual(ssh_run.call_count, 2)
        sleep.assert_called_once_with(0.5)


class SurfaceTest(unittest.TestCase):
    def test_target_service_carries_reason_and_retryable(self):
        from sandbox.application.target_service import TargetService, TargetResolutionError
        from sandbox.jobs.models import TargetRequest
        record = {**copy.deepcopy(RECORD), 'capabilities': []}
        for reason, retryable in (('probe_transient', True), ('identity_changed', False)):
            with self.subTest(reason=reason):
                service = TargetService(
                    config_loader=lambda root: {'root': '/synthetic/project', 'runtime': {'default': 'local'}},
                    remote_lookup=lambda name: copy.deepcopy(record),
                    capability_discovery=mock.Mock(
                        side_effect=ExecutionCapabilityUnavailable('x', reason=reason)))
                with self.assertRaises(TargetResolutionError) as failure:
                    service.resolve(TargetRequest('/synthetic/project', remote='box',
                                                  required_capability='job.exec'))
                self.assertEqual(failure.exception.code, 'remote_execution_capability_unavailable')
                self.assertEqual(failure.exception.data, {'reason': reason, 'retryable': retryable})

    def test_cli_envelope_reports_reason_and_retryable(self):
        import sandbox.cli as cli
        args = SimpleNamespace(json=True, remote='vps', cmd='job-start')
        with mock.patch.object(ec, '_sleep'):
            for responses, reason, retryable in (
                    ([connection_dropped()] * 3, 'probe_transient', True),
                    ([{**OBSERVED, 'ownership_marker': 'd' * 24}], 'identity_changed', False)):
                with self.subTest(reason=reason):
                    with self.assertRaises(ExecutionCapabilityUnavailable) as failure:
                        adopt_execution_capabilities('box', copy.deepcopy(RECORD),
                                                     mock.Mock(side_effect=responses))
                    mapped = cli._transient_remote_error(failure.exception, args)
                    output = StringIO()
                    with redirect_stdout(output), redirect_stderr(StringIO()), \
                            self.assertRaises(SystemExit):
                        cli._dispatch_remote_transport_error(mapped, args)
                    payload = json.loads(output.getvalue())
                    self.assertEqual(payload['code'], 'remote_execution_capability_unavailable')
                    self.assertEqual(payload['retryable'], retryable)
                    self.assertEqual(payload['detail'], {'reason': reason})
                    self.assertEqual(payload['error'], str(failure.exception))


if __name__ == '__main__':
    unittest.main()
