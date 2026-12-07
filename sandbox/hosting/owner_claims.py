"""Receipt-bound initial lifetime claim, after key preflight and admission.

The retained preparation supplies identity; input record fields remain data.
No JSON grant, callback, reservation flag or target-binding map is accepted.
"""
from __future__ import annotations

from dataclasses import replace
import hashlib
import json
import time

from sandbox.hosting.baselines import BaselineError
from sandbox.hosting.baselines.operations import OwnerJobOperation
from sandbox.hosting.canonical_held_writer import require_held_writer
from sandbox.hosting.owner_job_admission import _PreparedPeerOperation
from sandbox.hosting.owner_plans import PreparedOwnerTarget
from sandbox.hosting.lifetime import hoststore
from sandbox.hosting.shared_credentials.admission import require_committed, require_target_preparation
from sandbox.hosting.shared_credentials.service import _host_binding


def _refuse(code='host_target_claim_invalid'):
    raise BaselineError(code, 'admitted target claim is unavailable')


def require_claimed_prepared_target(target, *, operation):
    """Read actual host claim and original retained grant, never a local flag."""
    if type(target) is not PreparedOwnerTarget or type(operation) is not OwnerJobOperation:
        _refuse()
    target.require_current()
    return _observe_claimed_target(target, operation=operation)


def _observe_claimed_target(target, *, operation):
    """Host metadata observation only. Terminal callers check their own receipt."""
    now = int(time.time())
    record = hoststore.Store(target.owner.home).peek_owned(
        hoststore.compose_project_for(target.project, target.environment), now, uid=target.owner.uid)
    binding = record.get('owner_operation')
    if (record.get('state') != 'active' or record.get('copy_id') != target.copy_id
            or record.get('slug') != target.name or record.get('commit') != target.source_revision
            or record.get('target_binding') != {'version': 1, 'incarnation': target.incarnation}
            or type(binding) is not dict
            or (binding.get('job_id'), binding.get('request_id'), binding.get('operation_id'),
                binding.get('intent_digest')) != (operation.job_id, operation.request.request_id,
                    target._operation_id, target._intent_digest)):
        _refuse('host_target_claim_changed')
    if record.get('lifetime') == 'temporary':
        expires = hoststore.parse_rfc3339(record.get('expires_at'))
        if expires is None or expires <= now:
            _refuse('host_target_claim_expired')
    operation._peer_authority.original.require_input_digest(binding.get('claim_digest'))
    return record


def claim_admitted_target(receipt, *, operation, held_writer, claim_request):
    """Actual original writer/proof and receipt are independently mandatory.

    The factory holds the entire native set plus canonical lease/gate before
    entering this port. Capacity and lifetime effects start only after the
    original required-key preflight and committed admission have succeeded.
    """
    if (type(operation) is not OwnerJobOperation
            or type(operation._peer_authority) is not _PreparedPeerOperation
            or type(operation._peer_authority.target) is not PreparedOwnerTarget):
        _refuse()
    target = operation._peer_authority.target
    if receipt is not target._receipt:
        _refuse()
    intent = target._intent

    def require():
        operation.require()
        recipe = target.require_current()
        row = require_committed(receipt, intent_digest=intent.intent_digest())
        evidence = require_target_preparation(receipt, name=target.name, project=target.project,
            environment=target.environment, copy_id=target.copy_id, incarnation=target.incarnation,
            source_commit=target.source_revision)
        require_held_writer(held_writer, expected=_host_binding(intent, row, target.canonical.key))
        if evidence.operation_id != row.operation_id:
            _refuse()
        return recipe, row

    recipe, row = require()
    if (type(claim_request) is not dict or set(claim_request) - {
            'record', 'explicit_copy', 'lifetime_explicit', 'new_ttl'} or 'record' not in claim_request):
        _refuse()
    if any(type(claim_request[key]) is not bool for key in
           ('explicit_copy', 'lifetime_explicit', 'new_ttl') if key in claim_request):
        _refuse()
    # Detach ordinary data and reject unrepresentable/noncanonical wire values.
    try:
        encoded = json.dumps(claim_request, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
        if len(encoded) > 65536:
            _refuse()
        request = json.loads(encoded)
        draft_data = request['record']
        if (type(draft_data) is not dict or
                set(draft_data) - hoststore._KNOWN_KEYS - {'baseline_capability_digest'}):
            _refuse()
        caller = {'label': 'operator-' + hashlib.sha256(row.scope.principal_id.encode()).hexdigest()[:16],
                  'controller': intent.expected_installation.installation_id}
        draft_data['owner'] = caller
        draft = hoststore.parse_record(draft_data)
    except (ValueError, TypeError, OverflowError):
        _refuse()
    if (type(draft) is not hoststore.TargetRecord or draft.kind != 'stack'
            or (draft.project, draft.environment, draft.slug, draft.stack.copy_id, draft.stack.commit) !=
               (target.project, target.environment, target.name, target.copy_id, target.source_revision)
            or draft.front_door != target.owner.policy.front_door):
        _refuse()
    from sandbox.core import _hosting
    # The measured named plan may intentionally have no future manifest file.
    # Validate the resolver's actual pinned bytes/mapping without staging it.
    loaded = {**recipe.manifest, '_manifest_path': str(recipe.manifest_path)}
    validated = _hosting.validate_loaded(recipe.manifest_path.parent, loaded, target.environment,
                                        require_checkout=False)
    if (validated['project'] != target.project
            or set(draft.hostnames) != {route['hostname'] for route in validated['routes']}):
        _refuse('host_target_claim_manifest_changed')
    stack = validated.get('stack')
    if draft.stack.ports != (stack['ports'] if stack is not None else {}):
        _refuse('host_target_claim_manifest_changed')
    capability = validated.get('site_baseline')
    if capability is not None:
        from sandbox.hosting.baselines.models import Capability
        from sandbox.hosting.baselines.targets import capability_digest
        expected_capability = capability_digest(Capability.parse(capability))
    else:
        expected_capability = None
    if draft.extra.get('baseline_capability_digest') != expected_capability:
        _refuse('host_target_claim_manifest_changed')
    digest = hashlib.sha256(encoded).hexdigest()
    operation._peer_authority.original.require_input_digest(digest)
    binding = {'schema_version': 1, 'job_id': operation.job_id,
        'request_id': operation.request.request_id, 'operation_id': row.operation_id,
        'intent_digest': intent.intent_digest(), 'claim_digest': digest}
    store = hoststore.Store(target.owner.home)
    with store.lock():
        # A genuine exact replay is inspection, never another TTL/capacity write.
        records, invalid = store.load()
        if draft.compose_project in invalid:
            _refuse('host_target_claim_unknown')
        existing = records.get(draft.compose_project)
        if existing is not None and existing.state != 'reaped':
            if (existing.extra.get('owner_operation') != binding
                    or existing.extra.get('target_binding') != {'version': 1, 'incarnation': target.incarnation}
                    or existing.stack is None or existing.stack.copy_id != target.copy_id):
                _refuse('host_target_claim_conflict')
            require()
            return {'record': hoststore.view(existing, int(time.time())), 'new': False, 'replayed': True}
        request['caller'] = caller
        now = int(time.time())
        stored, decision, actual_caller = hoststore._plan_claim(store, request, now, write=True,
                                                             intended_incarnation=target.incarnation)
        stored = replace(stored, extra={**stored.extra, 'owner_operation': binding})
        # Store observation/policy/capacity checks may block. Revalidate after
        # them, immediately before the fixed durable lifetime publication.
        require()
        result = hoststore._publish_claim(store, stored, decision, actual_caller, now)
        require()
        return {**result, 'replayed': False}
