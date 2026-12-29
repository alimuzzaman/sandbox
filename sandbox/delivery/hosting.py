"""Bounded diagnostic writer; hosting owners retain all effect authority."""
from __future__ import annotations

import uuid
from sandbox.core._paths import RUNTIME_DIR
from .context import control_metadata, target_for_project, require_delivery_capabilities
from .models import (DeliveryError, canonical_digest, new_operation, now,
                     request_scope, scope_digest, terminal_digest,
                     operation_summary, TERMINAL, append_event, require_same)
from .repository import DeliveryRepository
from .server_binding import current_binding
from .service import evaluate_operation, is_server_owned, normalize_recovery_projection, outcome_summary


def _observed_event(operation, value):
    previous = operation['events'][-1] if operation['events'] else None
    if previous is not None and all(previous.get(key) == value.get(key)
                                    for key in ('phase', 'reason', 'references')):
        return operation
    return append_event(operation, value)


def capture_recovery_result(validated, remote_name, original_request_id, result):
    """Keep recovery results separate; they cannot finish the original workload."""
    import copy
    target = target_for_project(validated.get('manifest_root') or validated['project_root'], remote_name,
                                environment=validated['environment'])
    repository = DeliveryRepository(RUNTIME_DIR.parent)
    scope = request_scope(target)
    original = repository.lookup_request(scope, original_request_id)['operation']
    if original is None:
        raise DeliveryError('required_evidence_missing')
    if result['request_id'] == original_request_id:
        raise DeliveryError('request_conflict')
    outcome = copy.deepcopy(original['requested_outcome'])
    outcome['requested_at'] = now()
    operation = new_operation(original['target'], outcome, str(uuid.uuid4()),
                              result['request_id'], None)
    relation = {'kind': 'original_delivery', 'identifier': original['operation_id']}
    proof = {'kind': 'recovery_result', 'digest': canonical_digest(result)}
    operation['recovery_relations'] = [relation, proof]
    preflight = repository.preflight_request(scope, result['request_id'],
        operation['operation_id'], operation['intent_digest'])
    if preflight['status'] != 'available':
        previous = preflight['operation']
        if (preflight['status'] != 'existing' or previous is None
                or previous['recovery_relations'] != operation['recovery_relations']):
            raise DeliveryError('request_conflict')
        return operation_summary(previous)
    attempt = HostingAttempt.retained(operation)
    attempt.reserved = False
    attempt.reserve()
    attempt.block('authority', result.get('ok') is True,
                  proof_digest=proof['digest'], known=True)
    return attempt.finish(result.get('ok') is True,
                          uncertain=result.get('result_class') in {'uncertain', 'ambiguous'})


def recorded_request_scope(previous):
    """The delivery scope a target's hosting operation was admitted under.

    Worktree and stack checkout paths are part of the project identity, so an attempt
    admitted from a checkout that no longer exists (a stack's earlier source) is only
    reachable through the identity its hosting operation recorded.
    """
    target = previous.get('target') or {}
    try:
        return scope_digest({
            'project_identity': previous.get('project_identity'),
            'target_kind': 'hosted',
            'remote_name': target.get('remote'),
            'environment': target.get('environment'),
            'label': None,
        })
    except DeliveryError:
        raise DeliveryError('binding_mismatch', ('recorded project, remote or environment',)) from None


def recorded_operation_lookup(repository, current_target, recorded_operation, request_id):
    """Find ``request_id`` in the scope the target's hosting record names (spec 084).

    Only the exact request that record names, of the same remote, environment and
    runtime identity, and bound back to its recorded project identity and root.
    Returns None when the record does not name this request.
    """
    if not isinstance(recorded_operation, dict) or recorded_operation.get('request_id') != request_id:
        return None
    recorded_target = recorded_operation.get('target') or {}
    require_same([
        ('remote', recorded_target.get('remote') == current_target['remote_name']),
        ('environment', recorded_target.get('environment') == current_target['environment'])])
    operation = repository.lookup_request(
        recorded_request_scope(recorded_operation), request_id)['operation']
    if operation is None:
        return None
    old = operation['target']
    require_same([
        ('kind', operation.get('kind') == 'hosted_apply'),
        ('project_identity', old['project_identity'] == recorded_operation.get('project_identity')),
        ('project_root_digest',
         old['project_root_digest'] == recorded_operation.get('project_root_digest')),
        ('remote', old['remote_name'] == current_target['remote_name']),
        ('environment', old['environment'] == current_target['environment']),
        ('runtime_identity',
         old.get('runtime_identity') == current_target.get('runtime_identity'))])
    return operation


_RETIRED_REASON = {
    'code': 'effect_unknown',
    'message': 'Retired without evidence: the original owner exited before recording an outcome.'}


def _already_retired(operation, target, request_id):
    """Whether this is this target's own attempt and an operator has retired it."""
    old = operation['target']
    return (operation['kind'] == 'hosted_apply' and operation['request_id'] == request_id
            and operation['execution_state'] == 'interrupted'
            and operation['pinned_reason'] == _RETIRED_REASON
            and target.get('runtime_identity') is not None
            and all(old.get(key) == target.get(key)
                    for key in ('remote_name', 'environment', 'runtime_identity')))


def names_operation(recorded, operation_id):
    """Whether a target's hosting record names exactly this retained attempt. Read-only.

    A request id alone is not enough: another checkout can reuse it.
    """
    if not isinstance(recorded, dict) or not isinstance(recorded.get('request_id'), str):
        return False
    try:
        found = DeliveryRepository(RUNTIME_DIR.parent).lookup_request(
            recorded_request_scope(recorded), recorded['request_id'])['operation']
    except DeliveryError:
        return False
    return found is not None and found['operation_id'] == operation_id


def _selected_operation(validated, remote_name, original_request_id, recorded_operation):
    """The one retained attempt this checkout's request selects: its own scope first.

    Another scope is read only when this one never had such a request, and only through
    the hosting record of the target. A request whose detail has expired still belongs
    to this checkout, so it refuses ``delivery_request_expired``.
    """
    target = target_for_project(validated.get('manifest_root') or validated['project_root'], remote_name,
                                environment=validated['environment'])
    repository = DeliveryRepository(RUNTIME_DIR.parent)
    found = repository.lookup_request(request_scope(target), original_request_id)
    operation = found['operation']
    if operation is None and found['guard'] is not None:
        raise DeliveryError('delivery_request_expired')
    if operation is None:
        # A stack's later checkout has another identity; the target's own hosting
        # record still names the attempt the next apply's predecessor check reads.
        operation = recorded_operation_lookup(
            repository, target, recorded_operation() if recorded_operation else None,
            original_request_id)
    return repository, target, operation


def _retirable_operation(validated, remote_name, original_request_id, *, job_lookup,
                         recorded_operation=None):
    """The retained attempt ``original_request_id`` if it is open and its owner has ended.

    Read-only. Raises the refusal retirement would give: ``delivery_terminal_conflict``
    when it is already closed, ``authority_pending`` while its job can still report,
    ``delivery_request_expired`` when only its request guard is left.
    """
    repository, target, operation = _selected_operation(
        validated, remote_name, original_request_id, recorded_operation)
    if operation is None:
        raise DeliveryError('required_evidence_missing')
    if operation['target'].get('runtime_identity') != target.get('runtime_identity'):
        # One checkout can serve several hosted projects in one environment, and they
        # share a request scope. Retiring clears this target's fences, so the attempt
        # must be this target's own (spec 084).
        raise DeliveryError('binding_mismatch', ('runtime_identity',))
    if operation['execution_state'] in TERMINAL or operation['terminal_snapshot_digest'] is not None:
        # Already closed. Retiring it again would rewrite a settled outcome.
        raise DeliveryError('delivery_terminal_conflict')
    job_id = operation.get('job_id')
    if job_id is not None:
        try:
            job = job_lookup(job_id)
        except Exception:
            raise DeliveryError('required_evidence_missing') from None
        # Every non-terminal job lifecycle is still the authority over its own
        # attempt. Retiring during accepted/cancelling could close a record
        # while its owner is still able to publish the real outcome.
        if isinstance(job, dict) and job.get('lifecycle') in {
                'accepted', 'queued', 'running', 'cancelling'}:
            raise DeliveryError('authority_pending')
    return repository, operation


def interrupted_operation(validated, remote_name, original_request_id, *, job_lookup,
                          recorded_operation=None):
    """The summary of an attempt retirement would close, without closing it."""
    return operation_summary(_retirable_operation(
        validated, remote_name, original_request_id, job_lookup=job_lookup,
        recorded_operation=recorded_operation)[1])


def retire_interrupted_operation(validated, remote_name, original_request_id, *, job_lookup,
                                 recorded_operation=None):
    """Close an abandoned attempt that can never produce its own evidence.

    An owner that exits without recording a terminal outcome leaves the target
    fenced: ordinary apply refuses while the predecessor has no terminal
    snapshot, and observation recovery cannot retire it because the evidence it
    needs was never written. This closes that loop for an operator without
    inventing anything. The attempt becomes `interrupted`, its evidence stays
    exactly as incomplete as it really is, and the pinned reason records that a
    human retired it rather than an owner completing it.

    ``recorded_operation`` is a zero-argument callable returning the target's recorded
    hosting operation; it is read only when the current checkout's scope has no such
    request (a stack's later checkout, spec 084).

    An attempt that an operator already retired is not written again: its summary
    comes back with ``already_retired: True``. Any other closed attempt still
    refuses ``delivery_terminal_conflict``, also when another checkout retired an
    attempt with the same request id.
    """
    try:
        return _retire_open_operation(validated, remote_name, original_request_id,
                                      job_lookup=job_lookup, recorded_operation=recorded_operation)
    except DeliveryError as exc:
        # The second of two concurrent retires also arrives here, from its write.
        if exc.code != 'delivery_terminal_conflict':
            raise
        try:
            _, target, operation = _selected_operation(
                validated, remote_name, original_request_id, recorded_operation)
        except DeliveryError:
            operation = None
        if operation is None or not _already_retired(operation, target, original_request_id):
            raise
        return {**operation_summary(operation), 'already_retired': True}


def _retire_open_operation(validated, remote_name, original_request_id, *, job_lookup, recorded_operation):
    import copy
    repository, operation = _retirable_operation(
        validated, remote_name, original_request_id, job_lookup=job_lookup,
        recorded_operation=recorded_operation)
    candidate = copy.deepcopy(operation)
    at = now()
    candidate = append_event(candidate, {
        'at': at, 'phase': 'unknown',
        'reason': {'code': 'effect_unknown',
                   'message': 'An operator retired this attempt; its effects were never observed.'}})
    candidate.update(execution_state='interrupted', finished_at=at, updated_at=at,
                     phase='unknown', failure_stage=candidate.get('failure_stage'))
    candidate['pinned_reason'] = dict(_RETIRED_REASON)
    candidate.update(evaluate_operation(candidate))
    return operation_summary(repository.write_operation(candidate))


class RetainedDelivery(DeliveryError):
    def __init__(self, status, operation_id, operation=None, selector=None):
        self.selector = selector or {}
        self.status, self.operation_id, self.operation = status, operation_id, operation
        super().__init__('request_conflict' if status == 'request_conflict' else
                         'delivery_request_expired' if status == 'delivery_request_expired' else 'authority_pending')


class HostingAttempt:
    def __init__(self, validated, remote_name, entry, *, kind, request_id, job_id,
                 application, configuration_digest, machine_identity,
                 registered_host_digest, requirements):
        require_delivery_capabilities()
        self.selector = {'project_dir': str(validated.get('manifest_root') or validated['project_root']),
                         'stack': (validated.get('stack') or {}).get('slug')}
        self.repository = DeliveryRepository(RUNTIME_DIR.parent)
        target = target_for_project(validated.get('manifest_root') or validated['project_root'], remote_name,
                                    environment=validated['environment'])
        target.update(machine_identity=machine_identity, registered_host_digest=registered_host_digest)
        outcome = {'kind': kind, 'target_digest': canonical_digest(target),
                   'application': application, 'control': control_metadata(entry),
                   'configuration_digest': configuration_digest,
                   'route_contract_digest': None, 'requirements': requirements,
                   'requested_at': now()}
        self.operation = new_operation(target, outcome, str(uuid.uuid4()), request_id, job_id)
        self.scope = request_scope(target)
        preflight = self.repository.preflight_request(self.scope, request_id,
            self.operation['operation_id'], self.operation['intent_digest'])
        if preflight['status'] != 'available':
            raise self._retained(preflight)
        self.reserved = False

    def _retained(self, found):
        """The refusal for a request this store already has, with what its next command needs."""
        operation = found['operation']
        return RetainedDelivery(found['status'], found['operation_id'], operation, {
            **self.selector,
            'server_owned': operation is not None and is_server_owned(self.repository, operation)})

    def reserve(self, admission=None):
        if admission is not None:
            self.operation['admission'] = normalize_recovery_projection(
                admission, self.operation['target'], self.operation)
            if self.operation['admission']['state'] != 'known' or self.operation['admission']['result'] != 'passed':
                raise DeliveryError('binding_mismatch', ('admission',))
        self.operation.update(execution_state='running', started_at=now(), phase='admitted')
        self.operation = _observed_event(self.operation, {
            'at': self.operation['started_at'], 'phase': 'admitted',
            'reason': {'code': 'none', 'message': 'The original owner admitted this attempt.'}})
        result = self.repository.reserve_request(self.scope, self.operation['request_id'],
            self.operation['operation_id'], self.operation['intent_digest'], operation=self.operation,
            server_binding=current_binding(self.operation))
        if result['status'] != 'reserved':
            raise self._retained(result)
        self.operation, self.reserved = result['operation'], True

    def checkpoint(self, phase, effect=None, *, state='unknown'):
        previous_phase = self.operation['phase']
        previous_effect = next((item['state'] for item in self.operation['effects']
                                if item['name'] == effect), None)
        self.operation.update(phase=phase, updated_at=now())
        if effect is not None:
            value = {'name': effect, 'scope_digest': self.operation['requested_outcome']['target_digest'],
                     'state': state, 'observed_at': now()}
            for index, old in enumerate(self.operation['effects']):
                if old['name'] == effect:
                    self.operation['effects'][index] = value
                    break
            else:
                self.operation['effects'].append(value)
        if previous_phase != phase or (effect is not None and previous_effect != state):
            self.operation = _observed_event(self.operation, {
                'at': self.operation['updated_at'], 'phase': phase,
                'reason': {'code': 'effect_unknown' if state == 'unknown' and effect else 'failed' if state == 'failed' else 'none',
                           'message': 'Observed hosting phase' +
                               (': ' + effect + ' is ' + state if effect else '') + '.'}})
        self.operation = self.repository.write_operation(self.operation)

    @property
    def recorded_no_effect(self):
        """True until the first ``checkpoint``, which precedes every apply effect.

        ``checkpoint`` changes this copy before it writes, so a checkpoint whose
        write failed already counts as an effect.
        """
        return (self.reserved and self.operation['phase'] == 'admitted'
                and not self.operation['effects'])

    def block(self, kind, passed, *, generation=None, initializer=None, proof_digest=None,
              images=None, known=True, application_revision=None, contract_digest=None):
        value = {'source_kind': kind, 'observed_at': now(),
                 'target_digest': self.operation['requested_outcome']['target_digest'],
                 'applicability': 'required', 'state': 'known' if known else 'partial',
                 'result': ('passed' if passed else 'failed') if known else 'unknown',
                 'reason': {'code': ('none' if passed else 'failed') if known else 'partial',
                            'message': 'Authoritative hosting result.'},
                 'request_id': self.operation['request_id'], 'job_id': self.operation['job_id'],
                 'operation_id': self.operation['operation_id'], 'generation': generation,
                 'application_revision': application_revision,
                 'contract_digest': contract_digest}
        if initializer is not None:
            value['initializer_result'] = initializer
        if proof_digest is not None:
            value['proof_digest'] = proof_digest
        if images is not None:
            value['images'] = images
        self.operation[kind] = value

    def finish(self, succeeded, *, uncertain=False, failure_stage=None, reason_message=None):
        import copy
        candidate = copy.deepcopy(self.operation)
        if candidate['execution_state'] not in TERMINAL:
            candidate = _observed_event(candidate, {
                'at': now(), 'phase': 'unknown' if uncertain else 'terminal',
                'reason': {'code': 'effect_unknown' if uncertain else 'none' if succeeded else 'failed',
                           'message': 'Original hosting effects remain uncertain.' if uncertain else
                               'The original hosting owner reported success.' if succeeded else
                               (reason_message or 'The original hosting owner reported failure.')[:200]}})
        candidate.update(execution_state='unknown' if uncertain else 'succeeded' if succeeded else 'failed',
            finished_at=None if uncertain else now(), updated_at=now(),
            phase='unknown' if uncertain else 'terminal', failure_stage=failure_stage)
        if uncertain:
            candidate['pinned_reason'] = {'code': 'effect_unknown', 'message': 'Original effects remain uncertain.'}
        candidate.update(evaluate_operation(candidate))
        self.operation = self.repository.write_operation(candidate)
        return outcome_summary(self.operation, **getattr(self, 'selector', {}))

    def require_previous_snapshot(self, previous):
        """Require the exact retained terminal predecessor from its original scope."""
        if not previous:
            return
        request = previous.get('request_id')
        if not request or request == self.operation['request_id']:
            raise DeliveryError('authority_pending')

        previous_target = previous.get('target') or {}
        previous_evidence = previous.get('evidence') or {}
        previous_source = previous.get('source') or {}
        predecessor_scope = recorded_request_scope(previous)

        current_target = self.operation['target']
        require_same([
            ('project_root_digest', bool(previous.get('project_root_digest'))),
            ('remote', previous_target.get('remote') == current_target['remote_name']),
            ('environment', previous_target.get('environment') == current_target['environment'])])

        # Worktree paths are part of the project identity. Resolve the request
        # using the predecessor's retained scope, then bind it back to both the
        # old hosting snapshot and this attempt's stable remote identities.
        result = self.repository.lookup_request(predecessor_scope, request)
        old = result['operation']
        if old is None or old['execution_state'] not in TERMINAL or old['terminal_snapshot_digest'] is None:
            raise DeliveryError('required_evidence_missing')
        admission = old.get('admission') or {}
        old_target = old['target']
        old_application = old['requested_outcome']['application']
        old_scope = request_scope(old_target)
        source_artifact = previous_source.get('artifact')
        source_commit = previous_source.get('commit')
        config_digest = previous_evidence.get('config_digest')

        def same(name, *others):
            return bool(old_target.get(name)) and all(old_target[name] == other for other in others)

        require_same([
            ('kind', old['kind'] == 'hosted_apply'),
            ('request_scope', old_scope == predecessor_scope),
            ('request_id', old.get('request_id') == request),
            ('project_identity', old_target['project_identity'] == previous.get('project_identity')),
            ('project_root_digest',
             old_target['project_root_digest'] == previous.get('project_root_digest')),
            ('remote', old_target['remote_name'] == previous_target.get('remote')
             == current_target['remote_name']),
            ('environment', old_target['environment'] == previous_target.get('environment')
             == current_target['environment']),
            ('machine_identity', same('machine_identity', previous_evidence.get('machine_identity'),
                                      current_target.get('machine_identity'))),
            ('registered_host_digest',
             same('registered_host_digest', previous_evidence.get('host_identity'),
                  current_target.get('registered_host_digest'))),
            ('runtime_identity', old_target['runtime_identity']
             == previous_evidence.get('runtime_identity') == current_target.get('runtime_identity')),
            ('job_id', bool(previous.get('job_id')) and old.get('job_id')
             == previous.get('job_id') == admission.get('job_id')),
            ('starting_generation', type(previous.get('starting_generation')) is int
             and admission.get('generation') == previous.get('starting_generation')),
            ('source.clean', previous_source.get('clean') is True
             and old_application.get('dirty_policy') == 'clean_required'
             and old_application.get('dirty_digest') is None),
            ('source.identity',
             old_application.get('source_identity') == previous_source.get('identity')),
            ('source.commit', bool(source_commit) and old_application.get('commit')
             == source_commit == admission.get('application_revision')),
            ('source.artifact', source_artifact is not None
             and old_application.get('source_artifact') == source_artifact),
            ('config_digest', bool(config_digest) and old_application.get('config_digest')
             == config_digest == old['requested_outcome'].get('configuration_digest')
             and admission.get('contract_digest') == config_digest),
            ('terminal_snapshot_digest', old['terminal_snapshot_digest'] == terminal_digest(old))])

    def require_generation_snapshot(self, generation, results):
        """Require the exact predecessor owner's retained terminal diagnostic."""
        if generation is None:
            return
        matches = [request_id for request_id, row in results.items()
                   if (row.get('result') or {}).get('request_digest') == generation.get('request_digest')]
        if len(matches) != 1:
            raise DeliveryError('required_evidence_missing')
        old = self.repository.lookup_request(self.scope, matches[0])['operation']
        if old is None or old['execution_state'] not in TERMINAL or not old['terminal_snapshot_digest']:
            raise DeliveryError('required_evidence_missing')
        authority = old.get('authority') or {}
        require_same([
            ('generation', authority.get('generation') == generation.get('generation')),
            ('proof_digest', authority.get('proof_digest')
             == (results[matches[0]].get('result') or {}).get('transaction_digest')),
            ('configuration_digest', old['requested_outcome']['configuration_digest']
             == generation.get('configuration_digest'))])

    @classmethod
    def retained(cls, operation):
        attempt = cls.__new__(cls)
        attempt.repository = DeliveryRepository(RUNTIME_DIR.parent)
        attempt.operation = operation
        attempt.scope = request_scope(operation['target'])
        attempt.reserved = True
        return attempt

    def finish_activation(self, result, generation):
        """Observe a validated owner result without turning requested facts into proof."""
        app = self.operation['requested_outcome']['application']
        exact = bool(result['ok'] and generation
                     and generation.get('request_digest') == result['request_digest']
                     and generation.get('generation') == result['resulting_generation'])
        actual_plan = ((generation or {}).get('plan_set_digest')
                       or (generation or {}).get('plan_digest'))
        source = app['commit'] if exact and actual_plan == app['plan_digest'] else None
        configuration = (generation or {}).get('configuration_digest') if exact else None
        image = (generation or {}).get('image') or {}
        images = [image['manifest_digest']] if isinstance(image, dict) and image.get('manifest_digest') else None
        image_complete = True
        if (generation or {}).get('schema_version') == 2:
            from sandbox.hosting.images.activation.v2_models import VerifiedActivationGenerationV2
            checked = VerifiedActivationGenerationV2.from_mapping(generation)
            image_complete = len(checked.images) <= 32
            images = ([item['image_ref'].rsplit('@', 1)[-1] for item in checked.images]
                      if image_complete else None)
        for kind in ('authority', 'runtime', 'edge'):
            self.block(kind, result['ok'], generation=result['resulting_generation'],
                       initializer='passed' if exact and kind == 'runtime' else None,
                       proof_digest=result['transaction_digest'], images=images if kind == 'runtime' else None,
                       known=(result['result_class'] != 'uncertain' if kind == 'authority'
                              else exact and (source is not None and image_complete if kind == 'runtime' else True)),
                       application_revision=source, contract_digest=configuration)
        return self.finish(result['ok'], uncertain=result['result_class'] == 'uncertain',
                           failure_stage=None if result['ok'] else 'runtime')
