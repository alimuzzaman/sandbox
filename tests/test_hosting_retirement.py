"""Offline retirement outcomes after delivery effects and host lock contention."""
import copy
import io
import json
import subprocess
import tempfile
import types
import unittest
from contextlib import ExitStack, contextmanager, nullcontext, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from sandbox.commands import hosting as command
from sandbox.delivery import hosting as delivery
from sandbox.delivery.models import DeliveryError, new_operation, request_scope, target_digest
from sandbox.delivery.repository import DeliveryRepository
from tests.test_delivery_models import make_operation, make_target, make_terminal


class RetirementOutcomes(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.repository = DeliveryRepository(self.home)
        self.target = make_target()
        self.scope = request_scope(self.target)
        operation = make_operation('abandoned-apply')
        self.repository.reserve_request(
            self.scope, operation['request_id'], operation['operation_id'],
            operation['intent_digest'], operation=operation)
        self.original_operation = copy.deepcopy(self.retained())
        self.validated = {'project': 'site', 'project_root': '/fixture/project',
                          'environment': 'qa'}
        self.key = command.hosting.state_key('fixture-remote', self.validated)
        self.state = {'hosts': {self.key: {
            'active_operation': 'active', 'recovery_uncertainty': 'unknown',
            'image_activation': {'active': 'candidate'},
            'staged_revision': 'b' * 40, 'recorded_revision': 'a' * 40}}}
        self.before = copy.deepcopy(self.state)
        self.output, self.errors = io.StringIO(), io.StringIO()
        self.lock = Mock(return_value=nullcontext())
        self.save = Mock()
        stack = self.enterContext(ExitStack())
        stack.enter_context(patch.object(delivery, 'RUNTIME_DIR', self.home / 'runtime'))
        stack.enter_context(patch.object(delivery, 'target_for_project', return_value=self.target))
        stack.enter_context(patch.object(command, '_recovery_job_lookup',
                                        return_value={'lifecycle': 'failed'}))
        self.load = stack.enter_context(patch.object(command.hosting, 'load_host_state',
                                                     return_value=self.state))
        stack.enter_context(patch.object(command.hosting, 'save_host_state', self.save))
        stack.enter_context(patch('sandbox.hosting.recovery.repository.RecoveryRepository.state_lock',
                                 self.lock))
        stack.enter_context(redirect_stdout(self.output))
        stack.enter_context(redirect_stderr(self.errors))

    def invoke(self, json_mode=True):
        command._cmd_host_retire_delivery(
            self.validated, 'fixture-remote', types.SimpleNamespace(
                original_request_id='abandoned-apply', confirm=True, json=json_mode, lock_wait=1))

    def retained(self):
        return self.repository.lookup_request(self.scope, 'abandoned-apply')['operation']

    def recorded(self, target=None, request_id='abandoned-apply'):
        """What a target's hosting record says about one attempt."""
        target = target or self.target
        return {'request_id': request_id, 'project_identity': target['project_identity'],
                'project_root_digest': target['project_root_digest'],
                'target': {'remote': target['remote_name'], 'environment': target['environment']}}

    def answer(self, json_mode=True):
        """(exit code, payload or text) of one retire."""
        for stream in (self.output, self.errors):
            stream.truncate(0), stream.seek(0)
        code = 0
        try:
            self.invoke(json_mode)
        except SystemExit as stopped:
            code = stopped.code
        text = self.output.getvalue()
        return code, json.loads(text) if json_mode else text + self.errors.getvalue()

    def unproven_after_a_timeout(self):
        """The first retire closed the record, then never got the state lock."""
        revision = 'a' * 40
        self.state['hosts'][self.key] = {
            'staged_revision': revision, 'recorded_revision': revision,
            'runtime': {'state': 'unverified'}, 'config_digest': 'cfg',
            'source_state_identity': 'src', 'hosting_operation': self.recorded()}
        self.exhaust_lock()
        self.assertEqual(self.answer()[0], 1)
        self.assertEqual(self.retained()['execution_state'], 'interrupted')
        return self.state['hosts'][self.key]

    @staticmethod
    def decision(record):
        return command._runtime_apply_decision(
            previous=record, requested_revision='a' * 40, config_digest='cfg',
            source_state_identity='src', source_state_clean=True, exact_runtime_proven=False)

    def test_repeat_retire_reports_unproven_recorded_revision(self):
        record = self.unproven_after_a_timeout()
        self.assertEqual(self.decision(record), 'refuse')
        # The lock is still busy: the repeat says so and names the command to run.
        code, payload = self.answer()
        self.assertEqual((code, payload['ok'], payload['host_state_cleanup']), (1, False, 'pending'))
        self.assertEqual(payload['next_command'],
                         'sb host retire-delivery --remote fixture-remote --project-dir . '
                         '--environment qa --original-request-id abandoned-apply --confirm --json')
        self.assertIn('run: sb host retire-delivery', self.answer(False)[1])
        self.assertEqual(self.decision(record), 'refuse')
        self.save.assert_not_called()
        # With the lock free it finishes the cleanup, so the same commit can apply.
        self.lock.side_effect = None
        code, payload = self.answer()
        self.assertEqual((code, payload['already_retired'], payload['host_state_cleanup']),
                         (0, True, 'completed'))
        self.assertEqual(self.decision(record), 'full_recreate')
        self.save.assert_called_once_with(self.state)
        code, payload = self.answer()
        self.assertEqual((code, 'host_state_cleanup' in payload), (0, False))
        self.save.assert_called_once()

    def test_repeat_retire_never_cleans_a_record_that_changed_hands(self):
        self.unproven_after_a_timeout()
        self.lock.side_effect = None
        before = copy.deepcopy(self.state)
        newer = copy.deepcopy(self.state)
        newer['hosts'][self.key]['hosting_operation'] = self.recorded(request_id='newer-apply')
        reads = [self.state, self.state, newer]
        self.load.side_effect = lambda: reads.pop(0)
        self.assertEqual(self.answer()[0], 0)
        self.assertEqual(reads, [])
        # The same request id from another checkout is another attempt.
        self.load.side_effect = None
        self.state['hosts'][self.key]['hosting_operation'] = self.recorded(
            {**self.target, 'project_identity': 'other-checkout'})
        code, payload = self.answer()
        self.assertEqual((code, payload['host_state_cleanup']), (1, 'pending'))
        self.assertIn('sb delivery inspect', payload['next_command'])
        self.assertNotIn('retired_unproven_runtime', self.state['hosts'][self.key])
        self.assertEqual(before['hosts'][self.key]['staged_revision'],
                         self.state['hosts'][self.key]['staged_revision'])
        self.save.assert_not_called()

    def test_repeat_retire_preserves_current_scope_conflict(self):
        self.invoke()
        other = {**self.target, 'project_identity': 'other-checkout'}
        reused = new_operation(other, {**self.original_operation['requested_outcome'],
                                      'target_digest': target_digest(other)},
                               '22222222-2222-4222-8222-222222222222', 'abandoned-apply')
        self.repository.reserve_request(
            request_scope(other), reused['request_id'], reused['operation_id'],
            reused['intent_digest'], operation=reused)
        delivery.HostingAttempt.retained(reused).finish(False, failure_stage='runtime')
        with patch.object(delivery, 'target_for_project', return_value=other):
            code, payload = self.answer()
        self.assertEqual((code, payload['code']), (1, 'delivery_terminal_conflict'))
        self.assertNotIn('already_retired', payload)
        # The checkout that retired its own attempt still gets its own answer.
        code, payload = self.answer()
        self.assertEqual((code, payload['retired']['operation_id']),
                         (0, self.original_operation['operation_id']))

    def test_expired_current_scope_request_never_selects_other_checkout(self):
        here = {**self.target, 'project_identity': 'expired-checkout'}
        old = '2000-01-01T00:00:00Z'
        expired = make_terminal(new_operation(
            here, {**self.original_operation['requested_outcome'], 'requested_at': old,
                   'target_digest': target_digest(here)},
            '33333333-3333-4333-8333-333333333333', 'abandoned-apply'))
        self.repository.reserve_request(
            request_scope(here), expired['request_id'], expired['operation_id'],
            expired['intent_digest'], operation=expired)
        self.assertEqual(self.repository.lookup_request(request_scope(here), 'abandoned-apply')['status'],
                         'delivery_request_expired')

        def refused():
            stored, state = self.retained(), copy.deepcopy(self.state)
            with patch.object(delivery, 'target_for_project', return_value=here):
                code, payload = self.answer()
            self.assertEqual((code, payload['code']), (1, 'delivery_request_expired'))
            self.assertEqual((self.retained(), self.state), (stored, state))
            self.save.assert_not_called()
        # The target's hosting record names the other checkout's attempt: open first,
        # then retired with its revision claim still waiting for a cleanup.
        self.state['hosts'][self.key]['hosting_operation'] = self.recorded()
        refused()
        self.unproven_after_a_timeout()
        self.lock.side_effect = None
        refused()

    def exhaust_lock(self):
        @contextmanager
        def exhausted(**kwargs):
            raise TimeoutError('private lock path must not escape')
            yield
        self.lock.side_effect = exhausted

    def assert_partial(self):
        self.assertEqual(self.retained()['execution_state'], 'interrupted')
        self.assertIsNotNone(self.retained()['terminal_snapshot_digest'])
        self.assertFalse(self.retained()['delivery_succeeded'])
        self.assertEqual(self.retained()['evidence_completeness'], 'missing')
        self.assertEqual(self.state, self.before)
        self.save.assert_not_called()
        self.lock.assert_called_once_with(timeout_seconds=1)
        self.assertEqual(self.load.call_count, 1)
        self.assertNotIn('private lock path', self.output.getvalue() + self.errors.getvalue())

    def test_second_lock_timeout_json_retains_delivery_and_host_fences(self):
        self.exhaust_lock()
        with self.assertRaises(SystemExit) as stopped:
            self.invoke()
        self.assertEqual(stopped.exception.code, 1)
        payload = json.loads(self.output.getvalue())
        self.assertFalse(payload['ok'])
        self.assertEqual(payload['code'], 'operation_busy')
        self.assertEqual(payload['operation'], 'retire-delivery')
        self.assertEqual(payload['original_request_id'], 'abandoned-apply')
        self.assertTrue(payload['partial'])
        self.assertEqual(payload['retired']['execution_state'], 'interrupted')
        self.assertEqual(payload['host_state_cleanup'], 'pending')
        self.assertIn('inspect', payload['guidance'])
        self.assertEqual(self.errors.getvalue(), '')
        self.assert_partial()

    def test_a_refusal_names_the_field_that_differs(self):
        refusal = command.DeliveryError('binding_mismatch', ('runtime_identity',))
        with patch.object(command, 'retire_delivery', side_effect=refusal):
            with self.assertRaises(SystemExit):
                self.invoke()
            self.assertEqual(json.loads(self.output.getvalue())['detail'],
                             {'differs': ['runtime_identity']})
            with self.assertRaises(SystemExit):
                self.invoke(json_mode=False)
        self.assertIn('binding_mismatch (differs: runtime_identity);', self.errors.getvalue())

    def test_second_lock_timeout_text_is_bounded_and_truthful(self):
        self.exhaust_lock()
        with self.assertRaises(SystemExit) as stopped:
            self.invoke(False)
        self.assertEqual(stopped.exception.code, 1)
        self.assertEqual(self.output.getvalue(), '')
        self.assertIn('operation_busy', self.errors.getvalue())
        self.assertIn('retirement was recorded', self.errors.getvalue())
        self.assertIn('cleanup is pending', self.errors.getvalue())
        self.assertIn('inspect', self.errors.getvalue())
        self.assertLess(len(self.errors.getvalue()), 400)
        self.assert_partial()

    def test_success_json_still_cleans_host_state(self):
        self.invoke()
        payload = json.loads(self.output.getvalue())
        self.assertTrue(payload['ok'])
        self.assertEqual(payload['retired']['execution_state'], 'interrupted')
        record = self.state['hosts'][self.key]
        self.assertIsNone(record['active_operation'])
        self.assertIsNone(record['recovery_uncertainty'])
        self.assertIsNone(record['image_activation']['active'])
        self.assertIsNone(record['staged_revision'])
        self.assertTrue(record['retired_unproven_runtime'])
        self.save.assert_called_once_with(self.state)
        self.assertEqual(self.errors.getvalue(), '')

    def test_success_text_still_reports_interrupted_missing_evidence(self):
        self.invoke(False)
        self.assertEqual(self.output.getvalue(),
                         'retired abandoned-apply as interrupted (evidence missing)\n')
        self.assertEqual(self.errors.getvalue(), '')
        self.save.assert_called_once_with(self.state)

    def test_a_second_retire_succeeds_and_changes_nothing(self):
        self.invoke()
        first = json.loads(self.output.getvalue())
        self.assertNotIn('already_retired', first)
        stored, state = self.retained(), copy.deepcopy(self.state)
        self.save.reset_mock()
        self.output.truncate(0), self.output.seek(0)
        self.invoke()
        self.assertEqual(json.loads(self.output.getvalue()), {**first, 'already_retired': True})
        self.output.truncate(0), self.output.seek(0)
        self.invoke(False)
        self.assertIn('abandoned-apply was already retired at ', self.output.getvalue())
        self.assertEqual((self.retained(), self.state), (stored, state))
        self.save.assert_not_called()

    def test_a_second_retire_from_a_later_checkout_finds_the_retired_attempt(self):
        self.invoke()
        self.output.truncate(0), self.output.seek(0)
        later = {**self.target, 'project_identity': 'later-checkout'}
        self.state['hosts'][self.key]['hosting_operation'] = self.recorded()
        with patch.object(delivery, 'target_for_project', return_value=later):
            self.invoke()
        self.assertTrue(json.loads(self.output.getvalue())['already_retired'])
        for field in ('remote_name', 'environment', 'runtime_identity'):
            with self.subTest(field=field), self.assertRaises(SystemExit), \
                    patch.object(delivery, 'target_for_project', return_value={**later, field: 'other'}):
                self.invoke()

    def test_a_second_retire_reports_and_keeps_a_fence_on_the_target(self):
        self.invoke()
        self.output.truncate(0), self.output.seek(0)
        self.save.reset_mock()
        record = self.state['hosts'][self.key]
        record.update(hosting_operation={'request_id': 'abandoned-apply'}, active_operation='recovery')
        with self.assertRaises(SystemExit) as stopped:
            self.invoke()
        self.assertEqual(stopped.exception.code, 1)
        payload = json.loads(self.output.getvalue())
        self.assertEqual((payload['host_state_cleanup'], payload['already_retired']), ('pending', True))
        self.assertIn('sb delivery inspect', payload['next_command'])
        self.assertEqual(record['active_operation'], 'recovery')
        self.save.assert_not_called()
        # A newer apply owns the target now: its fence says nothing about this request.
        record['hosting_operation'] = {'request_id': 'newer-apply'}
        self.output.truncate(0), self.output.seek(0)
        self.invoke()
        self.assertTrue(json.loads(self.output.getvalue())['ok'])
        self.assertEqual(record['active_operation'], 'recovery')

    def test_two_concurrent_retires_both_succeed(self):
        write = DeliveryRepository.write_operation
        raced = []
        self.state['hosts'].clear()  # the other retire has also finished its cleanup

        def race(repository, operation):
            if not raced:
                raced.append(True)
                raced.append(delivery.retire_interrupted_operation(
                    self.validated, 'fixture-remote', 'abandoned-apply',
                    job_lookup=lambda _job: {'lifecycle': 'failed'}))
                operation = {**operation, 'updated_at': '2030-01-01T00:00:00Z'}
            return write(repository, operation)
        with patch.object(DeliveryRepository, 'write_operation', race):
            self.invoke()
        self.assertTrue(json.loads(self.output.getvalue())['already_retired'])
        self.assertEqual(self.retained()['finished_at'], raced[1]['finished_at'])

    def test_delivery_refusal_does_not_claim_partial_retirement(self):
        with patch.object(delivery, 'retire_interrupted_operation',
                          side_effect=DeliveryError('authority_pending')), \
                self.assertRaises(SystemExit) as stopped:
            self.invoke()
        self.assertEqual(stopped.exception.code, 1)
        payload = json.loads(self.output.getvalue())
        self.assertEqual(payload['code'], 'authority_pending')
        self.assertNotIn('partial', payload)
        self.assertNotIn('retired', payload)
        self.assertEqual(self.retained(), self.original_operation)
        self.lock.assert_not_called()
        self.save.assert_not_called()

    def test_interrupted_operation_reads_without_closing_it(self):
        lookup = lambda _job: {'lifecycle': 'failed'}  # noqa: E731
        summary = delivery.interrupted_operation(self.validated, 'fixture-remote', 'abandoned-apply',
                                                 job_lookup=lookup)
        self.assertEqual(summary['request_id'], 'abandoned-apply')
        self.assertEqual(self.retained(), self.original_operation)
        retired = command.retire_delivery(self.validated, 'fixture-remote', 'abandoned-apply', lock_wait=1)
        self.assertEqual(retired['execution_state'], 'interrupted')
        self.save.assert_called_once()
        with self.assertRaises(DeliveryError) as raised:
            delivery.interrupted_operation(self.validated, 'fixture-remote', 'abandoned-apply', job_lookup=lookup)
        self.assertEqual(raised.exception.code, 'delivery_terminal_conflict')

    def test_destroy_fence_written_between_phases_is_preserved(self):
        fenced = copy.deepcopy(self.state)
        fenced['hosts'][self.key]['active_operation'] = {'action': 'destroy'}
        self.load.side_effect = [self.state, fenced]
        with self.assertRaises(SystemExit) as stopped:
            self.invoke(False)
        self.assertEqual(stopped.exception.code, 1)
        self.assertIn('its fence was kept', self.errors.getvalue())
        self.assertEqual(fenced['hosts'][self.key]['active_operation'], {'action': 'destroy'})
        self.assertEqual(self.retained()['execution_state'], 'interrupted')
        self.save.assert_not_called()


class PreEffectFailure(unittest.TestCase):
    """Decision 0029: only an apply that provably changed nothing closes as failed.

    The real delivery body, record and ``host apply`` failure path run; the
    remote calls are the synthetic ones of the hosting owner fixture.
    """

    def setUp(self):
        from tests.test_hosting import _HostingOwnerFixture
        self.owner = _HostingOwnerFixture(self)
        self.holder = {}

    def failed_apply(self, *, before_effects=None):
        """The closed or open record of one failing apply."""
        with self.assertRaises(command._HOST_APPLY_FAILURES) as raised:
            self.owner.apply(delivery_holder=self.holder, before_effects=before_effects)
        self.assertTrue(self.holder['admission_committed'])
        command._close_failed_delivery(raised.exception, self.holder)
        return self.owner.delivery()['operation']

    def next_apply(self):
        """The next request's own predecessor check, against the recorded operation."""
        previous = self.owner.repository.load()['hosts'][self.owner.key]['hosting_operation']
        attempt = delivery.HostingAttempt.retained(copy.deepcopy(self.owner.delivery()['operation']))
        attempt.operation['request_id'] = 'next-request'
        attempt.require_previous_snapshot(previous)

    def preflight(self, error):
        return self.owner.patch.object(command._CaddyHostEdge, 'preflight', side_effect=error)

    def assert_fenced(self, record):
        self.assertEqual(record['execution_state'], 'unknown')
        self.assertIsNone(record['terminal_snapshot_digest'])
        with self.assertRaisesRegex(DeliveryError, 'required_evidence_missing'):
            self.next_apply()

    def test_an_edge_preflight_refusal_is_final_and_admits_the_next_apply(self):
        self.preflight(command.hosting.HostingError('wildcard_name_ineligible: fixture'))
        record = self.failed_apply()
        self.assertEqual((record['execution_state'], record['delivery_state'], record['failure_stage']),
                         ('failed', 'failed', 'admission'))
        self.assertEqual(record['effects'], [])
        self.assertIsNotNone(record['terminal_snapshot_digest'])
        self.next_apply()
        self.owner.prepare.assert_not_called()
        self.owner.push.assert_not_called()
        # The apply log has nothing of this attempt.
        self.assertIn('sb host status', self.holder['summary']['next_command'])

    def test_a_refused_route_read_is_final(self):
        self.owner.patch.object(command, '_read_remote_optional',
                                side_effect=command.hosting.HostingError('route state unknown'))
        self.assertEqual(self.failed_apply()['execution_state'], 'failed')

    def assert_closed_at_the_source(self, record):
        self.assertEqual((record['execution_state'], record['delivery_state'], record['failure_stage']),
                         ('failed', 'failed', 'source'))
        # The upload may still arrive: its own effect is never reported as known.
        self.assertEqual([(item['name'], item['state']) for item in record['effects']],
                         [('source_publish', 'unknown')])
        self.assertIsNotNone(record['terminal_snapshot_digest'])
        self.owner.update.assert_not_called()
        self.next_apply()

    def test_a_failure_before_the_deployed_files_change_admits_the_next_apply(self):
        """Decision 0032: an upload adds Git objects and a ref, never a file of the site."""
        for step, error in (('push', command.remote.RemotePushTimeout(240)),
                            ('push', command.remote.RemotePushFailed('git push to remote failed')),
                            ('push', command.remote.RemoteBranchDiverged()),
                            ('push', command.remote.RemotePushNoTime(1)),
                            ('prepare', command.hosting.HostingError('insufficient remote disk')),
                            ('source', subprocess.TimeoutExpired('ssh', 60))):
            with self.subTest(step=step, error=type(error).__name__):
                self.setUp()
                getattr(self.owner, step).side_effect = error
                self.assert_closed_at_the_source(self.failed_apply())
                # The apply log has nothing of this attempt.
                self.assertIn('sb host status', self.holder['summary']['next_command'])

    def test_a_wrong_upload_receipt_admits_the_next_apply(self):
        self.owner.push.return_value = 'f' * 40
        self.assert_closed_at_the_source(self.failed_apply())

    def test_a_failed_reserve_cleanup_does_not_keep_the_fence(self):
        """The next apply writes the same file again, and the cause keeps its code."""
        self.owner.push.side_effect = command.remote.RemotePushTimeout(240, sent='45% of the objects')
        self.owner.patch.object(command, '_release_host_apply_reservation',
                                side_effect=RuntimeError('the server is gone'))
        with self.assertRaises(command.hosting.HostingError) as raised:
            self.owner.apply(delivery_holder=self.holder)
        self.assertEqual(raised.exception.code, 'remote_push_timeout')
        self.assertEqual(raised.exception.detail, {'timeout_seconds': 240, 'sent': '45% of the objects'})
        self.assertIn('rollback-space cleanup: the server is gone', str(raised.exception))
        command._close_failed_delivery(raised.exception, self.holder)
        self.assert_closed_at_the_source(self.owner.delivery()['operation'])

    def test_a_defect_in_the_source_stage_keeps_its_record_open(self):
        """Only the named failures close a record, also when the cleanup fails as well."""
        for cleanup in (None, RuntimeError('the server is gone')):
            with self.subTest(cleanup=cleanup):
                self.setUp()
                self.owner.push.side_effect = KeyError('defect')
                release = self.owner.patch.object(command, '_release_host_apply_reservation',
                                                  side_effect=cleanup)
                with self.assertRaisesRegex(KeyError, 'defect') as raised:
                    self.owner.apply(delivery_holder=self.holder)
                release.assert_called_once()
                command._close_failed_delivery(raised.exception, self.holder)
                self.assertNotIn('site_unchanged', self.holder)
                self.assertEqual(self.owner.delivery()['operation']['execution_state'], 'running')
                if cleanup is not None:
                    self.assertIn('rollback-space cleanup: the server is gone',
                                  str(raised.exception.__cause__))

    def test_an_owner_reply_lost_during_the_cleanup_keeps_the_fence(self):
        self.owner.push.side_effect = command.remote.RemotePushTimeout(240)
        lost = []

        def release(*_args):
            lost.append(True)
            raise RuntimeError('completion is unknown')
        self.owner.patch.object(command, '_release_host_apply_reservation', side_effect=release)
        lease = self.owner.patch.object(command, '_release_host_apply_lease')
        with patch('sandbox.hosting.server_cli_target.owner_effect_unknown', side_effect=lambda _entry: bool(lost)):
            with self.assertRaisesRegex(command.hosting.HostingError, 'inspect the remote') as raised:
                self.owner.apply(delivery_holder=self.holder)
            command._close_failed_delivery(raised.exception, self.holder)
        self.assert_fenced(self.owner.delivery()['operation'])
        self.assertNotIn('site_unchanged', self.holder)
        lease.assert_not_called()  # the lost child may still run

    def test_a_failed_reset_keeps_the_fence(self):
        """The reset is the first step that changes the files the containers mount."""
        self.owner.update.side_effect = command.remote.RemotePushTimeout(1)
        self.assert_fenced(self.failed_apply())

    def test_a_push_failure_after_a_shared_zone_claim_keeps_the_fence(self):
        self.owner.push.side_effect = command.remote.RemotePushTimeout(240)
        self.assert_fenced(self.failed_apply(
            before_effects=lambda: self.holder.update(unrecorded_effect=True)))

    def test_a_push_whose_owner_reply_was_lost_keeps_the_fence(self):
        self.owner.push.side_effect = RuntimeError('completion is unknown')
        release = self.owner.patch.object(command, '_release_host_apply_reservation')
        with patch('sandbox.hosting.server_cli_target.owner_effect_unknown', return_value=True):
            self.assert_fenced(self.failed_apply())
        release.assert_not_called()  # its child may still run

    def test_a_job_that_ends_during_the_push_keeps_its_record_open(self):
        self.owner.push.side_effect = KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt) as raised:
            self.owner.apply(delivery_holder=self.holder)
        command._close_failed_delivery(raised.exception, self.holder)
        self.assertEqual(self.owner.delivery()['operation']['execution_state'], 'running')
        with self.assertRaisesRegex(DeliveryError, 'required_evidence_missing'):
            self.next_apply()

    def test_a_refused_replay_keeps_the_fence(self):
        """Only its retirement clears the unproven revision; a closed record cannot be retired."""
        self.owner.state['hosts'][self.owner.key] = {
            'recorded_revision': self.owner.commit, 'observed_runtime_revision': self.owner.commit,
            'config_digest': self.owner.config_digest(), 'runtime': {'state': 'ready'},
            'edge': {'state': 'pending'}}
        record = self.failed_apply()
        self.owner.push.assert_called_once()
        self.owner.update.assert_not_called()
        self.assert_fenced(record)

    def test_the_same_request_returns_its_outcome_and_changes_nothing(self):
        self.owner.push.side_effect = command.remote.RemotePushTimeout(240)
        first = self.failed_apply()
        self.owner.push.reset_mock(side_effect=True)
        with self.assertRaises(command.RetainedDelivery) as raised:
            self.owner.apply(delivery_holder={})
        self.assertEqual((raised.exception.status, raised.exception.operation), ('existing', first))
        self.owner.push.assert_not_called()

    def test_a_follow_finds_no_open_predecessor_after_a_push_timeout(self):
        self.owner.push.side_effect = command.remote.RemotePushTimeout(240)
        self.failed_apply()
        with self.assertRaises(DeliveryError) as raised:
            delivery.interrupted_operation(
                self.owner.validated, self.owner.remote_name, self.owner.context['request_id'],
                job_lookup=lambda _job: {'lifecycle': 'failed'})
        self.assertEqual(raised.exception.code, 'delivery_terminal_conflict')
        from sandbox.hosting.follow import apply as follow
        state = self.owner.repository.load()
        with patch('sandbox.core._hosting.load_host_state', return_value=state), \
                patch.object(follow, '_stack_manifest', return_value=self.owner.validated):
            self.assertIsNone(follow.default_predecessor(
                {'remote': self.owner.remote_name},
                {'slug': 'named', 'project': self.owner.validated['project'],
                 'environment': self.owner.validated['environment']}))

    def test_a_failed_checkpoint_write_keeps_the_fence(self):
        write = DeliveryRepository.write_operation
        failed = []

        def once(repository, operation):
            if not failed:
                failed.append(True)
                raise OSError('disk full')
            return write(repository, operation)
        with patch.object(DeliveryRepository, 'write_operation', once):
            record = self.failed_apply()
        self.assert_fenced(record)

    def test_a_shared_zone_claim_keeps_the_fence(self):
        self.preflight(RuntimeError('probe failed'))
        self.assert_fenced(self.failed_apply(
            before_effects=lambda: self.holder.update(unrecorded_effect=True)))

    def test_a_lost_owner_reply_keeps_the_fence(self):
        self.preflight(RuntimeError('probe failed'))
        with patch('sandbox.hosting.server_cli_target.owner_effect_unknown', return_value=True):
            self.assert_fenced(self.failed_apply())

    def test_an_interrupted_apply_keeps_its_record_open(self):
        self.preflight(KeyboardInterrupt())
        with self.assertRaises(KeyboardInterrupt) as raised:
            self.owner.apply(delivery_holder=self.holder)
        command._close_failed_delivery(raised.exception, self.holder)
        record = self.owner.delivery()['operation']
        self.assertEqual(record['execution_state'], 'running')
        with self.assertRaisesRegex(DeliveryError, 'required_evidence_missing'):
            self.next_apply()

    def test_the_closing_write_never_replaces_a_retired_record(self):
        def retire_then_refuse(*_args):
            delivery.retire_interrupted_operation(
                self.owner.validated, self.owner.remote_name, self.owner.context['request_id'],
                job_lookup=lambda _job: {'lifecycle': 'failed'})
            raise command.hosting.HostingError('refused')
        self.preflight(retire_then_refuse)
        self.assertEqual(self.failed_apply()['execution_state'], 'interrupted')
        self.assertTrue(self.holder['record_incomplete'])


class ClosingOrder(unittest.TestCase):
    """The whole ``host apply`` command, with the delivery body replaced."""

    def setUp(self):
        from tests.test_hosting_state_lock_reservation import ApplyHarness
        self.harness = ApplyHarness(self)
        self.project = self.harness.target('alpha', 'alpha.example.test')

    def attempt(self, finish):
        from tests.test_hosting_state_lock_reservation import FakeAttempt
        attempt = FakeAttempt(reserved=True)
        attempt.recorded_no_effect = True
        attempt.finish = finish
        return attempt

    def test_a_waiting_apply_starts_only_after_the_record_is_closed(self):
        import threading
        from tests.test_hosting_state_lock_reservation import deliver
        order, entered = [], threading.Event()
        waiting = threading.Thread(target=lambda: self.harness.apply(self.project), daemon=True)

        def refused(_validated, _runtime, _state, kwargs):
            def finish(*_args, **options):
                entered.wait(0.2)  # room for the waiting apply to enter too early
                order.append(('closed', options['uncertain'], options['failure_stage']))
            kwargs['delivery_holder'].update(attempt=self.attempt(finish), admission_committed=True)
            self.harness.effects['alpha'] = second
            waiting.start()
            raise command.hosting.HostingError('front_door_hostname_conflict')

        def second(*args):
            entered.set()
            order.append('next')
            return deliver(*args)
        self.harness.effects['alpha'] = refused
        payload = self.harness.apply(self.project)
        waiting.join(20)
        self.assertFalse(payload['ok'])
        self.assertEqual(order, [('closed', False, 'admission'), 'next'])

    def test_a_shared_zone_bind_marks_an_unrecorded_effect(self):
        finished = []

        def bound(_validated, _runtime, _state, kwargs):
            kwargs['delivery_holder'].update(
                attempt=self.attempt(lambda *_a, **options: finished.append(options)),
                admission_committed=True)
            kwargs['before_effects']()
            raise RuntimeError('edge preflight failed')
        self.harness.effects['alpha'] = bound
        decision = {'mode': 'shared', 'zone': 'example.test', 'generation': 1}
        with patch.object(command, '_coverage_decision', return_value=decision), \
                patch.object(command, 'ZoneCoverageClient'), \
                patch.object(command.targets, 'bind_pending') as bind:
            self.harness.apply(self.project)
        bind.assert_called_once()
        self.assertEqual([item['uncertain'] for item in finished], [True])

    def test_edge_error_omits_path_credentials(self):
        import urllib.error
        key = 'synthetic-Q7vX2mN9pL4kT8wR'

        def not_found(*_args, **_kwargs):
            raise urllib.error.HTTPError(f'https://alpha.example.test/health/{key}', 404, key, {}, io.BytesIO())

        def probe(*_args):
            with patch('sandbox.commands.hosting.urllib.request.build_opener') as opener, \
                    patch.object(command.time, 'sleep'):
                opener.return_value.open.side_effect = not_found
                command._verify_edge([{'hostname': 'alpha.example.test', 'mode': 'serve'}],
                                     healthcheck_path=f'/health/{key}?token={key}')

        def not_ready(*_args):
            validated = {'compose': {'service': 'web'}, 'deploy': {}}
            seen = {'complete': True, 'configured_services': ['web'],
                    'rows': [{'Service': 'web', 'State': key, 'Health': f'GET /health/{key}'}]}
            clock = [0.0]
            with patch.object(command, '_observe_host_runtime', return_value=seen), \
                    patch.object(command.time, 'monotonic', side_effect=lambda: clock[0]), \
                    patch.object(command.time, 'sleep',
                                 side_effect=lambda seconds: clock.__setitem__(0, clock[0] + seconds)):
                command._poll_post_compose_host_observation(
                    validated, {}, '/source', '/runtime', 'a' * 40, deadline_seconds=3)
        for effect, expected in (
                (probe, 'edge verification failed for alpha.example.test: HTTP 404 (healthcheck path)'),
                (not_ready, 'remote runtime source/topology/health did not become fully ready '
                            'before deadline: web unknown/unknown')):
            with self.subTest(effect=effect.__name__):
                self.harness.effects['alpha'] = effect
                payload = self.harness.apply(self.project)
                self.assertEqual(payload['message'], expected)
                self.assertNotIn(key, json.dumps(payload))
                args = types.SimpleNamespace(
                    action='apply', remote='myvps', project_dir=self.project,
                    environment=self.harness.validated[self.project]['environment'],
                    confirm=True, json=False, lock_wait=5, plan=False)
                with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err, \
                        self.assertRaises(SystemExit):
                    command.cmd_host(None, args)
                printed = out.getvalue() + err.getvalue() + ''.join(self.harness.output)
                self.assertIn(expected, printed)
                self.assertNotIn(key, printed)
