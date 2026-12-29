"""Synchronous callers observe original retained results without re-executing."""
import base64
import copy
import json
import threading
import unittest
from unittest import mock

from sandbox.application import server_cli_exec as execute
from sandbox.core import _remote
from sandbox.transports.remote_jobs import RemoteJobTransportError
from tests.test_server_cli import OWNER


def receipt():
    return {'ok': True, 'job_id': 'a' * 32, 'request_id': 'original-exec',
        'selector_digest': 'sha256:' + 'd' * 64, 'source': {'identity': 'sha256:' + 'e' * 64, 'commit': 'f' * 40},
        'execution_policy': {'provenance': {'server_cli.target_identity': OWNER.target_identity,
            'server_cli.ownership_marker': OWNER.ownership_marker, 'server_cli.runtime_revision': OWNER.runtime_revision,
            'server_cli.remote_name': 'box', 'server_cli.target_selector_digest': 'sha256:' + 'd' * 64,
            'server_cli.exec_service': 'wordpress', 'server_cli.exec_target': 'fixture/dev'}}}


def state(lifecycle='succeeded', exit_code=0):
    original = receipt()
    return {'ok': True, 'job_id': original['job_id'], 'request_id': original['request_id'],
        'kind': 'server-cli', 'target_kind': 'local', 'lifecycle': lifecycle, 'exit_code': exit_code,
        'source_identity': original['source']['identity'], 'source_commit': original['source']['commit'],
        'execution_policy_provenance_json': json.dumps(original['execution_policy']['provenance'])}


def outcome(exit_code=0):
    return {'ok': exit_code == 0, 'code': 'ok' if exit_code == 0 else 'host_exec_failed',
        'exit_code': exit_code, 'remote': 'box', 'target': 'fixture/dev', 'service': 'wordpress',
        'duration_ms': 10, 'stdout': 'original fixture output\n', 'stderr': '',
        'stdout_truncated': False, 'stderr_truncated': False}


def page(data, *, more=False, cursor='next-page'):
    return {'ok': True, 'job_id': 'a' * 32, 'stream': 'stdout', 'encoding': 'base64',
        'data': base64.b64encode(data).decode(), 'bytes_read': len(data), 'has_more': more, 'cursor': cursor}


def registration(**changes):
    # A new compatible service revision does not rewrite the original
    # job's revision; read-only ledger observation must keep that binding.
    return {'joined': True, 'control_transport': 'tailscale', 'tailscale_host': '100.64.1.2',
        'control_identity': {'schema_version': 1, 'target_identity': OWNER.target_identity},
        'mcp_service': {'ownership_marker': OWNER.ownership_marker, 'runtime_revision': '1' * 24}, **changes}


class ExecResultTests(unittest.TestCase):
    def observe(self, responses, *, budget_seconds=2, record=None, **options):
        with mock.patch.object(_remote, 'get_remote', return_value=record or registration()), \
                mock.patch('sandbox.resources.context.authenticated_target_identity', return_value={'target_identity': OWNER.target_identity}) as self.identity, \
                mock.patch('sandbox.transports.remote_jobs.RemoteJobTransport.control', side_effect=responses) as control, \
                mock.patch.object(_remote, 'deploy_exact_working_tree', side_effect=AssertionError('no staging')), \
                mock.patch.object(execute, 'submit_server_cli_exec', side_effect=AssertionError('never replay')):
            self.control = control
            return execute.read_server_cli_exec_result('box', receipt(), budget_seconds=budget_seconds, **options)

    def reads(self):
        return [call.args[1][0] for call in self.control.call_args_list]

    def test_waiting_read_reuses_the_printed_result_and_still_asks_for_the_status(self):
        result = self.observe([page(json.dumps(outcome(7)).encode()), state('failed', 7)],
            budget_seconds=60, wait_seconds=10, registration=registration())
        self.assertEqual(result['result'], outcome(7))
        self.assertEqual(self.reads(), ['job-output', 'job-status'])
        argv = self.control.call_args_list[0].args[1]
        self.assertEqual(argv[argv.index('--wait-seconds') + 1], '10')
        self.assertIn('--cursor', argv)
        self.identity.assert_not_called()

    def test_waiting_read_without_a_whole_result_reads_it_after_the_status(self):
        encoded = json.dumps(outcome()).encode()
        unusable = (page(b''), page(encoded[:20], more=True), page(encoded[:20]), page(b'[]'), {'ok': True},
            RemoteJobTransportError('dropped'))
        for early in unusable:
            with self.subTest(early=early):
                result = self.observe([early, state(), page(encoded)], wait_seconds=10)
                self.assertEqual(result['result'], outcome())
                self.assertEqual(self.reads(), ['job-output', 'job-status', 'job-output'])

    def test_a_printed_result_is_not_returned_while_the_job_still_runs(self):
        result = self.observe([page(json.dumps(outcome()).encode()), state('running')], wait_seconds=10)
        self.assertEqual((result['status'], result['result']), ('running', None))

    def test_printed_result_of_another_job_or_target_is_refused(self):
        printed = page(json.dumps(outcome()).encode())
        other = registration(control_identity={'schema_version': 1, 'target_identity': 'f' * 24})
        for early, options in (({**printed, 'job_id': 'b' * 32}, {}),
                               (printed, {'record': other, 'registration': other})):
            with self.subTest(options=options), self.assertRaises(execute.ServerCLIExecObservationUnavailable):
                self.observe([early, state()], wait_seconds=10, **options)

    def test_a_changed_registration_is_authenticated_again_before_the_read(self):
        for change in ({'tailscale_host': '100.64.9.9'}, {'ssh': 'other@203.0.113.20'}, {'control_identity': None}):
            with self.subTest(change=change):
                self.observe([state('running')], registration=registration(), record=registration(**change))
                self.identity.assert_called_once()

    def test_a_stuck_waiting_read_leaves_time_for_the_status_and_an_ordinary_read(self):
        # A lost connection can keep one read busy past its own timeout.
        for past_timeout in (0, 3):
            stuck = threading.Event()
            self.addCleanup(stuck.set)
            def control(_remote_name, argv, *, timeout):
                if '--wait-seconds' in argv:
                    stuck.wait(timeout + past_timeout)
                    raise RemoteJobTransportError('dropped')
                return state() if argv[0] == 'job-status' else page(json.dumps(outcome()).encode())
            with self.subTest(past_timeout=past_timeout):
                result = self.observe(control, wait_seconds=10)
                self.assertEqual(result['result'], outcome())
                self.assertEqual(self.reads(), ['job-output', 'job-status', 'job-output'])

    def test_running_job_is_observed_without_reading_child_output(self):
        result = self.observe([state('running')])
        self.assertEqual(result['status'], 'running')
        self.assertIsNone(result['result'])
        self.control.assert_called_once_with('box', ['job-status', 'a' * 32], timeout=mock.ANY)

    def test_terminal_original_result_reads_bounded_retained_pages_and_preserves_exit(self):
        value = outcome(7)
        encoded = json.dumps(value).encode()
        result = self.observe([state('failed', 7), page(encoded[:20], more=True), page(encoded[20:])])
        self.assertEqual(result['result'], value)
        self.assertEqual(result['receipt']['request_id'], 'original-exec')
        self.assertEqual(self.control.call_count, 3)
        for call in self.control.call_args_list:
            self.assertLessEqual(call.kwargs['timeout'], 2)
        self.assertIn('--cursor', self.control.call_args_list[-1].args[1])

    def test_changed_job_binding_refuses_before_any_output_read(self):
        for change in ({'request_id': 'another'}, {'source_commit': '2' * 40},
                       {'execution_policy_provenance_json': '{}'}, {'kind': 'exec'}):
            with self.subTest(change=change), self.assertRaises(execute.ServerCLIExecObservationUnavailable) as failure:
                self.observe([{**state(), **change}])
            self.assertEqual(failure.exception.job_id, 'a' * 32)
            self.assertEqual(failure.exception.request_id, 'original-exec')
            self.assertEqual(self.control.call_count, 1)

    def test_missing_output_and_wrong_result_service_preserve_known_receipt(self):
        for response in (page(b''), page(json.dumps({**outcome(), 'service': 'other'}).encode())):
            with self.subTest(response=response), self.assertRaises(execute.ServerCLIExecObservationUnavailable) as failure:
                self.observe([state(), response])
            self.assertNotIsInstance(failure.exception, execute.ServerCLIExecAcceptanceUnknown)
            self.assertEqual(failure.exception.job_id, 'a' * 32)

    def test_cursor_replay_cannot_repeat_pages_or_effects(self):
        repeated = page(b'{', more=True, cursor='same')
        with self.assertRaises(execute.ServerCLIExecObservationUnavailable):
            self.observe([state(), repeated, repeated])
        self.assertEqual(self.control.call_count, 3)

    def test_a_job_that_ended_without_output_is_a_named_final_answer(self):
        for lifecycle, code, status in (('timed_out', 'host_exec_job_timed_out', 124),
                ('cancelled', 'host_exec_job_cancelled', 1), ('interrupted', 'host_exec_job_interrupted', 1),
                ('failed', 'host_exec_result_missing', 1)):
            for started, says in (('2026-12-29T00:00:00Z', 'may have run in part'), (None, 'nothing ran')):
                with self.subTest(lifecycle=lifecycle, started=started):
                    result = self.observe([{**state(lifecycle, None), 'started_at': started}, page(b'')])['result']
                    self.assertEqual((result['ok'], result['code'], result['exit_code']), (False, code, status))
                    self.assertIn(says, result['error'])
                    self.assertIn('sb job-status ' + 'a' * 32 + ' --remote box', result['hint'])

    def test_a_lost_result_names_the_failed_read_and_its_cause(self):
        cases = (([RemoteJobTransportError('private detail')], 'job', 'remote_job_transport_error', None),
                 ([{**state(), 'request_id': 'another'}], 'job', 'record_mismatch', None),
                 ([state(), page(b'')], 'output', 'result_incomplete', 'succeeded'),
                 ([state(), RemoteJobTransportError('private detail')], 'output', 'remote_job_transport_error',
                  'succeeded'))
        for responses, step, cause, lifecycle in cases:
            with self.subTest(step=step, cause=cause), \
                    self.assertRaises(execute.ServerCLIExecObservationUnavailable) as failure:
                self.observe(responses)
            error = failure.exception
            self.assertEqual((error.exec_step, error.exec_cause, error.lifecycle), (step, cause, lifecycle))
            self.assertNotIn('private', str(error))

    def test_slot_refusal_is_retained_terminal_result_without_output_or_retry(self):
        result = self.observe([{**state('failed', None), 'termination_reason': 'anonymous_stdin_capacity_unavailable'}])
        self.assertEqual(result['result']['code'], 'anonymous_stdin_capacity_unavailable')
        self.assertEqual(result['result']['exit_code'], 1)
        self.assertEqual(self.control.call_count, 1)

    def test_target_or_receipt_changes_cannot_select_another_server(self):
        wrong = copy.deepcopy(receipt())
        wrong['execution_policy']['provenance']['server_cli.remote_name'] = 'other'
        with mock.patch.object(_remote, 'get_remote', side_effect=AssertionError('no lookup')):
            with self.assertRaises(execute.ServerCLIExecObservationUnavailable):
                execute.read_server_cli_exec_result('box', wrong)
