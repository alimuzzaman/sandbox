"""Regressions from isolated delivery diagnosis CLI/MCP acceptance fixtures."""
from __future__ import annotations

import contextlib
import copy
import hashlib
import io
from pathlib import Path
import tempfile
import types
import unittest
from unittest import mock
import uuid

from sandbox.delivery.context import target_for_project
from sandbox.commands.delivery import format_projection
from sandbox.delivery.models import (
    DeliveryError, canonical_digest, encoded, intent_digest, new_operation, now, operation_summary,
    reason, request_scope,
)
from sandbox.delivery.repository import DeliveryRepository
from sandbox.delivery.service import (
    DeliveryService, evaluate_operation, normalize_creation_receipt,
    normalize_job_projection, normalize_recovery_projection, next_command, outcome_lines, outcome_summary,
    unverified_checks, _next_action_reason,
)
from sandbox.server_config.models import creation_digest, validate_creation_context, validate_creation_receipt

from tests.test_hosting_state_lock_reservation import ENVIRONMENT, REMOTE


SOURCE_COMMIT = 'a' * 40
DEPLOYED_COMMIT = 'b' * 40
CONFIG_DIGEST = 'sha256:' + 'c' * 64


def hosted_source_target():
    root = '/tmp/fixture-hosted-project'
    return {
        'schema_version': 1, 'project_identity': 'fixture-project',
        'project_root_digest': 'sha256:' + hashlib.sha256(root.encode()).hexdigest(),
        'remote_name': 'fixture-remote',
        'registered_host_digest': 'sha256:' + '2' * 64,
        'machine_identity': 'fixture-machine', 'target_kind': 'hosted',
        'environment': 'qa', 'label': None, 'instance_id': None,
        'instance_incarnation_id': None, 'workspace_id': None,
        'runtime_identity': 'fixture-runtime',
    }


def hosted_source_operation(*, runtime_revision=DEPLOYED_COMMIT,
                            edge_revision=DEPLOYED_COMMIT,
                            runtime_config=CONFIG_DIGEST,
                            edge_config=CONFIG_DIGEST):
    target = hosted_source_target()
    artifact = {
        'schema_version': 1, 'kind': 'git_subtree', 'root_relative': 'site',
        'revision': DEPLOYED_COMMIT,
    }
    stamp = now()
    outcome = {
        'kind': 'hosted_apply', 'target_digest': canonical_digest(target),
        'application': {
            'source_identity': 'fixture-app', 'commit': SOURCE_COMMIT,
            'source_artifact': artifact, 'dirty_digest': None,
            'artifact_digest': None, 'config_digest': CONFIG_DIGEST,
            'plan_digest': None, 'proof_digest': None,
            'dirty_policy': 'clean_required',
        },
        'control': {
            'source_commit': 'd' * 40, 'source_runtime_revision': 'e' * 24,
            'installed_controller_runtime_revision': None,
            'capability_versions': {'delivery_outcomes_v1': 1},
        },
        'configuration_digest': CONFIG_DIGEST, 'route_contract_digest': None,
        'requirements': [
            {'kind': 'runtime_identity', 'applicability': 'required', 'source': 'fixture_owner'},
            {'kind': 'edge_proof', 'applicability': 'required', 'source': 'fixture_owner'},
        ],
        'requested_at': stamp,
    }
    operation = new_operation(target, outcome, str(uuid.uuid4()), 'request-hosted', 'job-hosted')
    common = {
        'target_digest': canonical_digest(target), 'applicability': 'required',
        'state': 'known', 'result': 'passed',
        'reason': {'code': 'none', 'message': 'Synthetic owner evidence.'},
        'operation_id': operation['operation_id'], 'request_id': operation['request_id'],
        'job_id': operation['job_id'],
    }
    operation['admission'] = {'source_kind': 'admission', 'observed_at': stamp,
        **common, 'application_revision': SOURCE_COMMIT, 'contract_digest': CONFIG_DIGEST}
    operation['runtime'] = {'source_kind': 'runtime', 'observed_at': stamp,
        **common, 'application_revision': runtime_revision, 'contract_digest': runtime_config}
    operation['edge'] = {'source_kind': 'edge', 'observed_at': stamp,
        **common, 'application_revision': edge_revision, 'contract_digest': edge_config}
    operation.update(execution_state='succeeded', started_at=stamp, finished_at=stamp,
                     updated_at=stamp, phase='terminal', failure_stage=None)
    return operation


def hosted_admission_projection(operation):
    target = operation['target']
    artifact = operation['requested_outcome']['application']['source_artifact']
    return {
        'schema_version': 1,
        'admission': {
            'project_identity': target['project_identity'],
            'project_root_digest': target['project_root_digest'],
            'remote': target['remote_name'],
            'environment': target['environment'],
            'request_id': operation['request_id'], 'job_id': operation['job_id'],
            'starting_generation': 1, 'accepted_at': 1,
            'accepted_before_effects': True, 'digest': 'sha256:' + 'f' * 64,
            'source_schema': 2,
            'target': {'remote': target['remote_name'], 'project': 'fixture-project',
                       'environment': target['environment']},
            'source': {'clean': True, 'commit': SOURCE_COMMIT,
                       'identity': 'fixture-app', 'artifact': artifact},
            'evidence': {
                'host_identity': target['registered_host_digest'],
                'runtime_identity': target['runtime_identity'],
                'machine_identity': target['machine_identity'],
                'source_identity': 'fixture-app', 'config_digest': CONFIG_DIGEST,
            },
        },
    }


def hosted_job_projection(operation):
    return {'schema_version': 1, 'job': {
        'project_identity': operation['target']['project_identity'],
        'project_root': '/tmp/fixture-hosted-project',
        'job_id': operation['job_id'], 'request_id': operation['request_id'],
        'source_commit': SOURCE_COMMIT, 'lifecycle': 'succeeded',
        'finished_at': 1, 'started_at': 1, 'accepted_at': 1,
    }}


def delivery_fixture(project, request_id, *, succeeded=True, wrong_incarnation=False):
    """Construct closed synthetic owner evidence without creating an instance."""
    target = target_for_project(project, 'fixture-remote', label='default')
    stamp = now()
    outcome = {
        'kind': 'deploy_exposure', 'target_digest': canonical_digest(target),
        'application': {'source_identity': target['project_root_digest'], 'commit': 'a' * 40,
            'dirty_digest': None, 'artifact_digest': None, 'config_digest': 'sha256:' + 'b' * 64,
            'plan_digest': None, 'proof_digest': None, 'dirty_policy': 'overlay_declared'},
        'control': {'source_commit': 'c' * 40, 'source_runtime_revision': 'd' * 24,
            'installed_controller_runtime_revision': None,
            'capability_versions': {'delivery_outcomes_v1': 1}},
        'configuration_digest': 'sha256:' + 'b' * 64, 'route_contract_digest': None,
        'requirements': [{'kind': 'runtime_health', 'applicability': 'required', 'source': 'fixture_owner'}],
        'requested_at': stamp,
    }
    operation = new_operation(target, outcome, str(uuid.uuid4()), request_id)
    fields = {
        'schema_version': 1, 'delivery_intent_digest': operation['intent_digest'],
        'target_scope_digest': request_scope(target), 'project_identity': target['project_identity'],
        'project_root_digest': target['project_root_digest'], 'label': 'default',
        'instance_config_digest': 'sha256:' + 'e' * 64, 'create_allowed': True,
    }
    context = validate_creation_context({
        'schema_version': 1, 'operation_id': operation['operation_id'], 'request_id': request_id,
        'job_id': None, 'intent_digest': creation_digest(fields), 'intent_fields': fields,
        'project_identity': target['project_identity'], 'project_root_digest': target['project_root_digest'],
        'label': 'default',
    })
    receipt = validate_creation_receipt({key: context[key] for key in (
        'schema_version', 'operation_id', 'request_id', 'job_id', 'intent_digest',
        'project_identity', 'project_root_digest', 'label')} | {
        'instance_id': 'fixture-instance', 'instance_incarnation_id': 'inc_' + '1' * 32,
        'relation': 'reused', 'owner_commit_at': stamp, 'completion': 'succeeded',
        'completed_at': stamp, 'result_code': None,
    })
    operation['creation'] = normalize_creation_receipt(receipt, target, operation, creation_context=context)
    operation['runtime'] = {
        'source_kind': 'runtime', 'observed_at': stamp, 'target_digest': canonical_digest(target),
        'applicability': 'required', 'state': 'known', 'result': 'passed' if succeeded else 'failed',
        'reason': {'code': 'none' if succeeded else 'failed', 'message': 'Synthetic fixture health.'},
        'operation_id': operation['operation_id'], 'request_id': request_id, 'job_id': None,
        'instance_incarnation_id': 'inc_' + ('2' if wrong_incarnation else '1') * 32,
        # Availability evidence must not copy the requested commit/config.
        'application_revision': None, 'contract_digest': None,
    }
    operation.update(execution_state='succeeded' if succeeded else 'failed', started_at=stamp,
        finished_at=stamp, updated_at=stamp, phase='terminal', failure_stage=None if succeeded else 'runtime')
    operation.update(evaluate_operation(operation))
    return operation


def retain_fixture(repository, operation):
    initial = new_operation(operation['target'], operation['requested_outcome'],
        operation['operation_id'], operation['request_id'], operation['job_id'])
    repository.reserve_request(request_scope(operation['target']), operation['request_id'],
        operation['operation_id'], operation['intent_digest'], operation=initial)
    return repository.write_operation(operation)


HOSTED_CHECKS = ('workload', 'runtime_identity', 'runtime_health', 'initializer', 'edge_proof')


def finished_apply(home, *, revision=DEPLOYED_COMMIT, edge_known=True, selector=None, **finish):
    """Record a hosted apply the way ``host apply`` does, and return its summary.

    ``revision=None`` is a manifest that declares no ``pushed_commit_sha`` variable.
    """
    from sandbox.delivery.hosting import HostingAttempt
    source = hosted_source_operation()
    outcome = copy.deepcopy(source['requested_outcome'])
    outcome['requirements'] = [{'kind': name, 'applicability': 'required', 'source': 'hosting_owner'}
                               for name in HOSTED_CHECKS]
    operation = new_operation(source['target'], outcome, str(uuid.uuid4()), 'request-hosted', 'job-hosted')
    operation['admission'] = dict(source['admission'], operation_id=operation['operation_id'])
    with mock.patch('sandbox.delivery.hosting.RUNTIME_DIR', home / 'runtime'):
        attempt = HostingAttempt.retained(operation)
        if selector is not None:
            attempt.selector = selector
        attempt.reserve()
        source_publish = finish.pop('source_publish', None)
        if source_publish is not None:
            attempt.checkpoint('source', 'source_publish', state=source_publish)
        if finish.get('blocks', True):
            for kind in ('authority', 'runtime', 'edge'):
                attempt.block(kind, True, generation=1, initializer='passed' if kind == 'runtime' else None,
                              known=revision is not None if kind == 'runtime' else edge_known if kind == 'edge' else True,
                              application_revision=revision, contract_digest=CONFIG_DIGEST)
        finish.pop('blocks', None)
        succeeded = finish.pop('succeeded', True)
        return attempt.finish(succeeded, **finish), attempt.operation


class TestOpenChecksAreNamed(unittest.TestCase):
    """An unfinished delivery names its checks and one command (feedback d11a3ac7, 40e38514)."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix='delivery-checks-')
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name) / 'home'

    def inspect(self, **kwargs):
        target = hosted_source_target()
        service = DeliveryService(DeliveryRepository(self.home), target_resolver=lambda **_query: target)
        return service.inspect(project_dir='/work/my app', remote=target['remote_name'],
                               environment=target['environment'], **kwargs)

    def names(self, value):
        return [item['check'] for item in value['unverified_checks']]

    def test_apply_without_a_source_revision_names_the_check_and_its_fix(self):
        summary, _operation = finished_apply(self.home, revision=None, selector={'project_dir': '/work/app'})

        self.assertEqual((summary['execution_state'], summary['delivery_state']), ('succeeded', 'incomplete'))
        self.assertEqual(summary['reason'], {'code': 'required_evidence_missing', 'message':
            'Unverified checks: workload, runtime_identity, runtime_health, initializer.'})
        checks = {item['check']: item for item in summary['unverified_checks']}
        self.assertEqual(set(checks), {'workload', 'runtime_identity', 'runtime_health', 'initializer'})
        self.assertEqual(checks['runtime_identity']['state'], 'unverified')
        self.assertEqual(checks['runtime_identity']['observed'], 'partial/unknown')
        self.assertIn('NAME: pushed_commit_sha', checks['runtime_identity']['detail'])
        self.assertIn('runtime_identity', checks['workload']['detail'])
        self.assertEqual(summary['next_command'],
                         'sb host status --project-dir /work/app --remote fixture-remote --environment qa --json')

    def test_unproven_public_edge_is_the_only_check_named(self):
        summary, _operation = finished_apply(self.home, edge_known=False,
                                             selector={'project_dir': '/work/app', 'stack': 'my-stack'})
        self.assertEqual(self.names(summary), ['edge_proof'])
        self.assertEqual(summary['reason']['message'], 'Unverified checks: edge_proof.')
        self.assertEqual(summary['next_command'], 'sb host status --remote fixture-remote --name my-stack --json')

    def test_complete_apply_result_keeps_its_closed_fields(self):
        summary, operation = finished_apply(self.home)
        self.assertTrue(summary['delivery_succeeded'])
        self.assertEqual(summary, operation_summary(operation))
        self.assertEqual(outcome_lines(summary), [])

    def test_uncertain_apply_points_at_the_runtime_read_not_its_own_ended_job(self):
        summary, operation = finished_apply(self.home, blocks=False, succeeded=False, uncertain=True,
                                            failure_stage='initializer')
        self.assertEqual(self.names(summary), ['execution', *HOSTED_CHECKS])
        self.assertEqual(summary['unverified_checks'][0]['observed'], 'unknown at initializer')
        self.assertTrue(summary['next_command'].startswith('sb host diagnose '))
        self.assertIsNone(operation['next_action'])

    def test_failed_apply_points_at_its_log(self):
        summary, _operation = finished_apply(self.home, blocks=False, succeeded=False, failure_stage='runtime')
        self.assertEqual(summary['unverified_checks'][0], {
            'check': 'execution', 'state': 'failed', 'observed': 'failed at runtime',
            'detail': 'The operation did not finish.'})
        self.assertIn('sb host logs ', summary['next_command'])
        self.assertIn('--apply-log', summary['next_command'])

    def test_an_apply_that_failed_before_the_site_changed_is_final(self):
        """Decisions 0029 and 0031: neither wrote to the apply log, and neither blocks the next apply."""
        for stage, effect, unchanged in (('admission', None, True), ('source', 'unknown', True),
                                         ('source', 'configured', False)):
            with self.subTest(stage=stage, effect=effect):
                self.setUp()
                summary, _operation = finished_apply(
                    self.home, blocks=False, succeeded=False, failure_stage=stage, source_publish=effect)
                self.assertIn('sb host status ' if unchanged else 'sb host logs ', summary['next_command'])
                message = self.inspect()['next_action_reason']['message']
                self.assertEqual('a new apply is allowed, retire-delivery is not needed' in message, unchanged)

    def test_inspect_names_the_same_checks_without_changing_the_record(self):
        summary, operation = finished_apply(self.home, revision=None)
        repository = DeliveryRepository(self.home)
        before = repository.path.read_bytes()
        for selectors in ({'request_id': 'request-hosted'}, {}):
            with self.subTest(selectors=selectors):
                result = self.inspect(**selectors)
                self.assertEqual(result['unverified_checks'], summary['unverified_checks'])
                self.assertEqual(result['next_command'], "sb host status --project-dir '/work/my app' "
                                 "--remote fixture-remote --environment qa --json")
                message = result['next_action_reason']['message']
                self.assertIn('runtime_identity', message)
                self.assertIn('a new apply is allowed, retire-delivery is not needed', message)
                self.assertNotIn('unverified_checks', result['latest_attempt'])
        self.assertEqual(repository.path.read_bytes(), before)
        text = format_projection(result)
        self.assertIn('  runtime_identity: unverified (partial/unknown). ', text)
        self.assertEqual(text.count('sb host status'), 1)
        self.assertIn('--name my-stack', self.inspect(stack='my-stack')['next_command'])
        self.assertEqual(operation['terminal_snapshot_digest'],
                         repository.get(operation['operation_id'])['terminal_snapshot_digest'])

    def test_inspect_names_checks_of_a_record_with_the_old_message(self):
        operation = hosted_source_operation(runtime_revision=None)
        operation.update(evaluate_operation(operation))
        operation['reason'] = {'code': 'required_evidence_missing',
                               'message': 'A required delivery check remains unverified.'}
        retained = retain_fixture(DeliveryRepository(self.home), operation)
        result = self.inspect(request_id='request-hosted')
        self.assertEqual(self.names(result), ['runtime_identity'])
        self.assertEqual(result['selected_operation']['reason'], retained['reason'])

    def test_running_delivery_lists_pending_checks_and_waits_for_its_job(self):
        operation = hosted_source_operation()
        operation.update(execution_state='running', phase='runtime', finished_at=None, runtime=None, edge=None)
        operation.update(evaluate_operation(operation))
        self.assertEqual([(item['check'], item['state'], item['observed']) for item in unverified_checks(operation)],
                         [('runtime_identity', 'pending', 'missing'), ('edge_proof', 'pending', 'missing')])
        self.assertEqual(next_command(operation), 'sb job-status job-hosted --local --wait --follow-children')

    def test_delivery_next_command_reads_the_remote_ledger(self):
        """A server's own delivery names the remote; this machine's job stays in the local ledger."""
        from sandbox.delivery.hosting import HostingAttempt, RetainedDelivery
        job_id = 'a' * 32
        source = hosted_source_operation()
        binding = {'schema_version': 1, 'job_id': job_id, 'target_identity': 'a' * 24,
                   'ownership_marker': 'b' * 24, 'runtime_revision': 'c' * 24, 'target': source['target'],
                   'request_id': 'request-hosted'}
        for owned, where in ((True, '--remote fixture-remote'), (False, '--local')):
            with self.subTest(server_owned=owned), tempfile.TemporaryDirectory() as folder:
                home = Path(folder)
                operation = new_operation(source['target'], source['requested_outcome'], str(uuid.uuid4()),
                                          'request-hosted', job_id)
                operation.update(execution_state='running', phase='runtime')
                with mock.patch('sandbox.delivery.hosting.RUNTIME_DIR', home / 'runtime'), \
                        mock.patch('sandbox.delivery.hosting.current_binding', return_value=dict(
                            binding, operation_id=operation['operation_id']) if owned else None):
                    attempt = HostingAttempt.retained(operation)
                    attempt.selector = {'project_dir': '/work/app'}
                    attempt.reserve()
                    expected = f'sb job-status {job_id} {where} --wait --follow-children'
                    service = DeliveryService(DeliveryRepository(home), target_resolver=lambda **_query: source['target'])
                    result = service.inspect(project_dir='/work/app', remote='fixture-remote',
                                             environment='qa', request_id='request-hosted')
                    self.assertEqual(result['next_command'], expected)
                    # What a repeated apply prints about the attempt that still runs.
                    with self.assertRaises(RetainedDelivery) as existing:
                        attempt.reserve()
                    retained = existing.exception
                    self.assertEqual(outcome_summary(retained.operation, **retained.selector)['next_command'], expected)

    def test_conflicting_check_is_named(self):
        operation = hosted_source_operation(edge_revision=SOURCE_COMMIT)
        result = evaluate_operation(operation)
        self.assertEqual(result['reason'], {'code': 'conflicting', 'message':
            'The retained identities disagree for: edge_proof.'})
        self.assertEqual([(item['check'], item['state']) for item in unverified_checks(operation)],
                         [('edge_proof', 'conflicting')])

    def test_every_requirement_is_named_within_the_stored_limits(self):
        kinds = (*HOSTED_CHECKS, 'exposure', 'public_release_identity')
        for selected in [(kind,) for kind in kinds] + [kinds]:
            with self.subTest(selected=selected):
                operation = hosted_source_operation()
                operation['requested_outcome']['requirements'] = [
                    {'kind': kind, 'applicability': 'required', 'source': 'fixture_owner'} for kind in selected]
                operation['intent_digest'] = intent_digest(operation['requested_outcome'])
                operation.update(admission=None, runtime=None, edge=None)
                operation.update(evaluate_operation(operation))
                self.assertEqual([item['check'] for item in unverified_checks(operation)],
                                 ['admission', *selected])
                self.assertIn(selected[0], operation['reason']['message'])
                self.assertLessEqual(len(encoded(operation_summary(operation))), 2048)
                self.assertFalse(evaluate_operation(operation)['delivery_succeeded'])
                reason(_next_action_reason(operation, None))

    def test_unfinished_exposure_offers_one_observation(self):
        operation = delivery_fixture('/tmp', 'exposure')
        operation['runtime'] = None
        operation.update(evaluate_operation(operation))
        self.assertEqual([item['check'] for item in unverified_checks(operation)], ['runtime_health'])
        self.assertEqual(next_command(operation, project_dir='/work/app'),
                         'sb delivery inspect --project-dir /work/app --remote fixture-remote '
                         '--label default --request-id exposure --observe --json')
        self.assertIsNone(next_command(operation, observed=True))


class TestApplyCommandNamesOpenChecks(unittest.TestCase):
    """``sb host apply`` prints the named checks and the command, as JSON and as text."""

    def setUp(self):
        from tests.test_hosting_state_lock_reservation import ApplyHarness, deliver
        directory = tempfile.TemporaryDirectory(prefix='delivery-apply-')
        self.addCleanup(directory.cleanup)
        self.summary, self.operation = finished_apply(
            Path(directory.name), revision=None, selector={'project_dir': '/work/app'})
        self.harness = ApplyHarness(self)
        self.project = self.harness.target('alpha', 'alpha.example.test')
        self.deliver = deliver

    def plain(self):
        from sandbox.commands import hosting as hosting_cmd
        args = types.SimpleNamespace(action='apply', remote=REMOTE, project_dir=self.project,
                                     environment=ENVIRONMENT, confirm=True, json=False, lock_wait=5, plan=False)
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output), \
                contextlib.suppress(SystemExit):
            hosting_cmd.cmd_host({}, args)
        return output.getvalue() + '\n'.join(self.harness.output)

    def assert_named(self, text):
        self.assertIn('runtime_identity: unverified (partial/unknown)', text)
        self.assertEqual(text.count('Next command: ' + self.summary['next_command']), 1)

    def test_successful_apply_with_open_checks(self):
        self.harness.effects['alpha'] = lambda *args: dict(self.deliver(*args), delivery=self.summary)
        payload = self.harness.apply(self.project)
        self.assertTrue(payload['ok'])
        self.assertIn('runtime_identity', [item['check'] for item in payload['delivery']['unverified_checks']])
        self.assertEqual(payload['delivery']['next_command'], self.summary['next_command'])
        self.assert_named(self.plain())

    def test_complete_apply_prints_no_checks(self):
        self.assertNotIn('Open checks', self.plain())

    def test_repeated_request_names_the_checks_of_the_original(self):
        from sandbox.delivery.hosting import RetainedDelivery

        def repeated(*_args):
            raise RetainedDelivery('existing', self.operation['operation_id'], self.operation,
                                   {'project_dir': '/work/app', 'stack': None})
        self.harness.effects['alpha'] = repeated
        payload = self.harness.apply(self.project)
        self.assertFalse(payload['ok'])
        self.assertEqual(payload['delivery'], self.summary)
        self.assert_named(self.plain())

    def test_failed_apply_names_what_stayed_open(self):
        from tests.test_hosting_state_lock_reservation import FakeAttempt

        def failing(_validated, _runtime, _state, kwargs):
            attempt = FakeAttempt(reserved=True)
            attempt.finish = lambda *_args, **_kwargs: self.summary
            kwargs['delivery_holder'].update(attempt=attempt, admission_committed=True)
            raise RuntimeError('synthetic failure')
        self.harness.effects['alpha'] = failing
        text = self.plain()
        self.assertIn('synthetic failure', text)
        self.assert_named(text)


class TestDeliveryService(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix='delivery-service-')
        self.addCleanup(self.directory.cleanup)
        self.home = Path(self.directory.name) / 'home'
        self.project = Path(self.directory.name) / 'project'
        self.project.mkdir()
        self.repository = DeliveryRepository(self.home)
        self.service = DeliveryService(self.repository, target_resolver=lambda **query: target_for_project(
            query['project_dir'], query['remote'], label=query['label'], environment=query['environment']))

    def inspect(self, **kwargs):
        return self.service.inspect(project_dir=str(self.project), remote='fixture-remote', label='default', **kwargs)

    def retain(self, request, **kwargs):
        return retain_fixture(self.repository, delivery_fixture(self.project, request, **kwargs))

    def test_failed_latest_attempt_does_not_hide_retained_success(self):
        first = self.retain('fixture-a')
        failed = self.retain('fixture-b', succeeded=False)
        projection = self.inspect(request_id='fixture-b')
        self.assertTrue(projection['ok'])
        self.assertEqual(projection['latest_attempt']['operation_id'], failed['operation_id'])
        self.assertFalse(projection['latest_attempt']['delivery_succeeded'])
        self.assertEqual(projection['selected_operation']['failure_stage'], 'runtime')
        self.assertEqual(projection['latest_retained_complete_success']['operation_id'], first['operation_id'])
        self.assertIsNone(projection['current_observation'])
        self.assertIsNone(projection['next_action'])
        self.assertEqual(projection['next_action_reason']['code'], 'failed')
        self.assertIn('runtime verification', projection['next_action_reason']['message'])
        self.assertEqual(projection['selected_operation']['reason']['code'], 'failed')

    def test_complete_nonterminal_waits_for_authority_without_inventing_action(self):
        operation = delivery_fixture(self.project, 'still-running')
        operation.update(execution_state='running', phase='runtime', finished_at=None,
                         delivery_succeeded=False, delivery_state='incomplete')
        operation.update(evaluate_operation(operation))
        retained = retain_fixture(self.repository, operation)
        result = self.inspect(request_id='still-running')
        self.assertEqual(result['selected_operation']['operation_id'], retained['operation_id'])
        self.assertEqual(result['selected_operation']['evidence_completeness'], 'complete')
        self.assertFalse(result['selected_operation']['delivery_succeeded'])
        self.assertIsNone(result['next_action'])
        self.assertEqual(result['next_action_reason']['code'], 'authority_pending')

    def test_legacy_failure_guidance_does_not_rewrite_terminal_explanation(self):
        operation = delivery_fixture(self.project, 'legacy-failure', succeeded=False)
        operation['reason'] = {'code': 'required_evidence_missing',
                               'message': 'Legacy retained explanation.'}
        retained = retain_fixture(self.repository, operation)
        before = self.repository.path.read_bytes()
        result = self.inspect(request_id='legacy-failure')
        self.assertEqual(result['selected_operation']['reason'], retained['reason'])
        self.assertEqual(result['selected_operation']['terminal_snapshot_digest'], retained['terminal_snapshot_digest'])
        self.assertEqual(result['next_action_reason']['code'], 'failed')
        self.assertIsNone(result['next_action'])
        self.assertEqual(self.repository.path.read_bytes(), before)

    def test_missing_attempt_with_conflicting_owner_evidence_guides_exact_scope_retry(self):
        operation = hosted_source_operation()
        target = operation['target']
        raw = hosted_admission_projection(operation)
        raw['admission']['project_root_digest'] = 'sha256:' + '9' * 64
        service = DeliveryService(
            self.repository,
            target_resolver=lambda **_query: target,
            owner_readers={
                'admission': lambda _target, _operation: normalize_recovery_projection(raw, _target),
            },
        )

        result = service.inspect(
            project_dir=str(self.project), remote=target['remote_name'],
            environment=target['environment'], label=target['label'],
            operation_id=str(uuid.uuid4()),
        )

        self.assertEqual(result['error']['code'], 'missing')
        self.assertEqual(result['recorded_source_evidence']['admission']['state'], 'conflicting')
        self.assertEqual(result['next_action_reason']['code'], 'binding_mismatch')
        self.assertIn('project_root', result['next_action_reason']['message'])
        self.assertIn('request_id', result['next_action_reason']['message'])
        self.assertNotIn('/tmp/fixture-hosted-project', result['next_action_reason']['message'])

    def test_missing_operation_selector_with_retained_history_guides_request_id(self):
        retained = self.retain('fixture-retained-request')

        result = self.inspect(operation_id=str(uuid.uuid4()))

        self.assertEqual(result['error']['code'], 'missing')
        self.assertEqual(result['latest_attempt']['request_id'], retained['request_id'])
        self.assertEqual(result['next_action_reason']['code'], 'binding_mismatch')
        self.assertIn('request_id', result['next_action_reason']['message'])
        self.assertIn('operation_id', result['next_action_reason']['message'])

    def test_recovery_is_separate_from_immutable_original_failure(self):
        original = self.retain('original-failed', succeeded=False)
        recovered = delivery_fixture(self.project, 'recovery-succeeded')
        recovered['recovery_relations'] = [{'kind': 'original_delivery',
                                           'identifier': original['operation_id']}]
        recovered = retain_fixture(self.repository, recovered)
        before = self.repository.path.read_bytes()
        result = self.inspect(request_id='original-failed')
        self.assertEqual(result['selected_operation']['terminal_snapshot_digest'], original['terminal_snapshot_digest'])
        self.assertFalse(result['selected_operation']['delivery_succeeded'])
        self.assertEqual(result['recovery_operations']['completeness'], 'known')
        self.assertEqual([row['operation_id'] for row in result['recovery_operations']['operations']],
                         [recovered['operation_id']])
        self.assertEqual(self.repository.path.read_bytes(), before)

    def test_incarnation_disagreement_cannot_be_complete_success(self):
        first = self.retain('fixture-a')
        wrong = self.retain('fixture-identity', wrong_incarnation=True)
        projection = self.inspect(request_id='fixture-identity')
        self.assertTrue(projection['ok'])
        self.assertFalse(projection['selected_operation']['delivery_succeeded'])
        self.assertEqual(projection['selected_operation']['evidence_completeness'], 'conflicting')
        self.assertEqual(projection['latest_retained_complete_success']['operation_id'], first['operation_id'])
        self.assertEqual(projection['selected_operation']['operation_id'], wrong['operation_id'])

    def test_availability_proof_does_not_invent_application_identity(self):
        operation = self.retain('fixture-availability')
        self.assertTrue(operation['delivery_succeeded'])
        self.assertIsNone(operation['runtime']['application_revision'])
        self.assertIsNone(operation['runtime']['contract_digest'])
        self.assertEqual(operation['requested_outcome']['application']['commit'], 'a' * 40)

    def test_nested_source_join_keeps_c_for_admission_and_job_but_t_for_runtime_and_edge(self):
        operation = hosted_source_operation()
        admission = normalize_recovery_projection(
            hosted_admission_projection(operation), operation['target'], operation)
        job = normalize_job_projection(
            hosted_job_projection(operation), operation['target'], operation)

        self.assertEqual(admission['application_revision'], SOURCE_COMMIT)
        self.assertEqual(job['application_revision'], SOURCE_COMMIT)
        self.assertEqual(operation['runtime']['application_revision'], DEPLOYED_COMMIT)
        self.assertEqual(operation['edge']['application_revision'], DEPLOYED_COMMIT)
        self.assertTrue(evaluate_operation(operation)['delivery_succeeded'])

    def test_nested_source_runtime_and_edge_joins_reject_c_or_wrong_configuration(self):
        cases = (
            {'runtime_revision': SOURCE_COMMIT},
            {'runtime_config': 'sha256:' + 'd' * 64},
            {'edge_revision': SOURCE_COMMIT},
            {'edge_config': 'sha256:' + 'd' * 64},
        )
        for changes in cases:
            with self.subTest(changes=changes):
                result = evaluate_operation(hosted_source_operation(**changes))
                self.assertFalse(result['delivery_succeeded'])
                self.assertEqual(result['delivery_state'], 'incomplete')
                self.assertEqual(result['evidence_completeness'], 'conflicting')

    def test_nested_source_missing_runtime_observation_stays_incomplete(self):
        result = evaluate_operation(hosted_source_operation(runtime_revision=None))
        self.assertFalse(result['delivery_succeeded'])
        self.assertEqual(result['delivery_state'], 'incomplete')
        self.assertEqual(result['evidence_completeness'], 'partial')

    def test_terminal_rewrite_refused_and_request_guard_retained(self):
        operation = self.retain('fixture-a')
        scope = request_scope(operation['target'])
        altered = copy.deepcopy(operation)
        altered['reason']['message'] = 'Different terminal result.'
        with self.assertRaises(DeliveryError) as raised:
            self.repository.write_operation(altered)
        self.assertEqual(raised.exception.code, 'delivery_terminal_conflict')
        self.assertEqual(self.repository.get(operation['operation_id']), operation)
        repeated = self.repository.preflight_request(scope, 'fixture-a', str(uuid.uuid4()), operation['intent_digest'])
        conflicting = self.repository.preflight_request(scope, 'fixture-a', str(uuid.uuid4()), 'sha256:' + 'f' * 64)
        self.assertEqual(repeated['status'], 'existing')
        self.assertEqual(repeated['operation_id'], operation['operation_id'])
        self.assertEqual(conflicting['status'], 'request_conflict')

    def test_pagination_preserves_order_and_reads_do_not_change_store(self):
        first = self.retain('fixture-a')
        second = self.retain('fixture-b', succeeded=False)
        before = hashlib.sha256(self.repository.path.read_bytes()).digest()
        page_one = self.inspect(limit=1)
        page_two = self.inspect(limit=1, cursor=page_one['history']['next_cursor'])
        self.assertEqual([row['operation_id'] for row in page_one['history']['operations']], [second['operation_id']])
        self.assertEqual([row['operation_id'] for row in page_two['history']['operations']], [first['operation_id']])
        self.assertIsNone(page_two['history']['next_cursor'])
        self.assertEqual(hashlib.sha256(self.repository.path.read_bytes()).digest(), before)

    def test_missing_history_is_explicit_and_does_not_initialize_store(self):
        projection = self.inspect()
        self.assertTrue(projection['ok'])
        self.assertEqual(projection['history']['completeness'], 'missing')
        self.assertEqual(projection['history']['returned_count'], 0)
        self.assertIsNone(projection['latest_retained_complete_success'])
        self.assertFalse(self.home.exists())

    def test_missing_request_does_not_fall_back_to_success(self):
        self.retain('fixture-a')
        projection = self.inspect(request_id='fixture-missing')
        self.assertTrue(projection['ok'])
        self.assertEqual(projection['error']['code'], 'missing')
        self.assertIsNone(projection['selected_operation'])

    def test_retire_interrupted_operation_requires_job_lookup_evidence(self):
        from sandbox.delivery.hosting import retire_interrupted_operation
        target = hosted_source_target()
        op = hosted_source_operation()
        op.update(request_id='interrupted-req', job_id='missing-job-id', execution_state='running', finished_at=None)
        self.repository.reserve_request(request_scope(target), 'interrupted-req', op['operation_id'], op['intent_digest'], operation=op)

        def failing_job(job_id):
            raise RuntimeError("job missing")

        with tempfile.TemporaryDirectory() as pdir:
            validated = {'project_root': pdir, 'environment': target['environment']}
            with mock.patch('sandbox.delivery.hosting.target_for_project', return_value=target), \
                    mock.patch('sandbox.delivery.hosting.RUNTIME_DIR', self.home / 'runtime'):
                with self.assertRaisesRegex(DeliveryError, 'required_evidence_missing'):
                    retire_interrupted_operation(
                        validated, target['remote_name'], 'interrupted-req',
                        job_lookup=failing_job,
                    )

    def test_require_previous_snapshot_rejects_interrupted_predecessor_without_admission(self):
        from sandbox.delivery.hosting import HostingAttempt, retire_interrupted_operation
        target = hosted_source_target()
        op = hosted_source_operation()
        op.update(request_id='interrupted-req-2', job_id='job-1', execution_state='running', finished_at=None, admission=None)
        self.repository.reserve_request(request_scope(target), 'interrupted-req-2', op['operation_id'], op['intent_digest'], operation=op)

        with tempfile.TemporaryDirectory() as pdir:
            validated = {'project_root': pdir, 'environment': target['environment']}
            with mock.patch('sandbox.delivery.hosting.target_for_project', return_value=target), \
                    mock.patch('sandbox.delivery.hosting.RUNTIME_DIR', self.home / 'runtime'), \
                    mock.patch('sandbox.delivery.hosting.require_delivery_capabilities'):
                retired = retire_interrupted_operation(
                    validated, target['remote_name'], 'interrupted-req-2',
                    job_lookup=lambda j: None,
                )

                attempt = HostingAttempt(
                    validated, target['remote_name'], {'provisioned': True}, kind='hosted_apply',
                    request_id='req-next', job_id='job-next',
                    application=copy.deepcopy(op['requested_outcome']['application']),
                    configuration_digest=CONFIG_DIGEST, machine_identity=target['machine_identity'],
                    registered_host_digest=target['registered_host_digest'], requirements=[],
                )
                with self.assertRaisesRegex(DeliveryError, 'binding_mismatch'):
                    attempt.require_previous_snapshot(retired)


if __name__ == '__main__':
    unittest.main()
