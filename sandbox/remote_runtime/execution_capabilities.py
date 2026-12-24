"""Adopt actual installed CLI contracts without granting an operator role."""
import re
import subprocess
import time

# Closed causes. Only a transient probe failure is safe to retry blindly:
# nothing was submitted and the remote's identity was never observed.
IDENTITY_CHANGED = 'identity_changed'
CAPABILITY_MISSING = 'capability_missing'
PROBE_TRANSIENT = 'probe_transient'
PROBE_REFUSED = 'probe_refused'
RECORD_INVALID = 'record_invalid'
REASONS = frozenset({IDENTITY_CHANGED, CAPABILITY_MISSING, PROBE_TRANSIENT,
                     PROBE_REFUSED, RECORD_INVALID})

_DISCOVERY_PREFIX = 'installed job capability discovery is unavailable'
# Pauses between read-only probe attempts; two retries, all before acceptance.
_PROBE_BACKOFF = (0.5, 1.5)
_sleep = time.sleep
# Transport error codes that mean the call never got an answer back.
_TRANSIENT_CODES = frozenset({'remote_ssh_timeout', 'remote_home_resolution_timeout'})
_REFUSAL_CODES = frozenset({'tailnet_ssh_denied', 'tailnet_ssh_check_required'})


class ExecutionCapabilityUnavailable(RuntimeError):
    code = 'remote_execution_capability_unavailable'
    reason = None
    retryable = False

    def __init__(self, message='', *, reason=None, retryable=None):
        super().__init__(message)
        if reason is None:
            # Raised with a message only (older callers): keep their meaning.
            if message.startswith(_DISCOVERY_PREFIX):
                reason = PROBE_TRANSIENT
            elif 'identity changed' in message:
                reason = IDENTITY_CHANGED
            else:
                reason = CAPABILITY_MISSING
        if reason not in REASONS:
            raise ValueError(f'unknown execution capability reason: {reason!r}')
        self.reason = reason
        self.retryable = (reason == PROBE_TRANSIENT) if retryable is None else bool(retryable)


def _transient(exc):
    """True when the probe never got an answer: a timeout or a dropped connection."""
    if getattr(exc, 'code', None) in _REFUSAL_CODES or getattr(exc, 'remote_code', None):
        return False
    if getattr(exc, 'connection_failed', False) is True:
        return True
    if getattr(exc, 'code', None) in _TRANSIENT_CODES or getattr(exc, 'error_code', None) in _TRANSIENT_CODES:
        return True
    return isinstance(exc, (subprocess.TimeoutExpired, ConnectionError, TimeoutError))


def no_answer(exc):
    """True when a job check failed without an answer from the remote."""
    if isinstance(exc, ExecutionCapabilityUnavailable):
        return exc.retryable
    return _transient(exc)


def _probe(request):
    """Run the read-only discovery call, retrying only transient failures."""
    attempts = len(_PROBE_BACKOFF) + 1
    for attempt in range(attempts):
        try:
            return request(['job-capabilities'])
        except Exception as exc:
            if getattr(exc, 'code', None) in _REFUSAL_CODES:
                refusal = ExecutionCapabilityUnavailable(str(exc), reason=PROBE_REFUSED)
                refusal.code = exc.code
                raise refusal from None
            if not _transient(exc):
                if getattr(exc, 'remote_code', None):
                    raise ExecutionCapabilityUnavailable(
                        'the remote refused job capability discovery; no job was submitted. '
                        'Run `sb remote service status <remote>`; a retry alone will not clear it',
                        reason=PROBE_REFUSED) from None
                raise ExecutionCapabilityUnavailable(
                    'the installed remote CLI does not answer job capability discovery; '
                    'no job was submitted and this is not denied owner access. '
                    'Update the remote with `sb remote service migrate <remote>`',
                    reason=CAPABILITY_MISSING) from None
            cause = getattr(exc, 'code', None) or type(exc).__name__
            if attempt + 1 < attempts:
                _sleep(_PROBE_BACKOFF[attempt])
    raise ExecutionCapabilityUnavailable(
        f'{_DISCOVERY_PREFIX}: the pre-acceptance capability probe failed transiently '
        f'({cause}) on {attempts} attempts; no job was submitted, so retrying is safe',
        reason=PROBE_TRANSIENT) from None


def _identity_changed(field, observed):
    reported = ('a different' if isinstance(observed, str) and re.fullmatch('[0-9a-f]{24}', observed)
                else 'no valid')
    return ExecutionCapabilityUnavailable(
        f'installed job service identity changed: the remote reports {reported} {field} '
        'for this registration; no job was submitted. Do not retry blindly: run '
        '`sb remote service status <remote>`, then `sb remote join` if the service was replaced',
        reason=IDENTITY_CHANGED)


def adopt_execution_capabilities(name, record, request):
    """Read supported discovery, preserve pins and CAS only local metadata."""
    if record.get('joined') is not True or record.get('control_transport') != 'tailscale':
        return record
    observed = _probe(request)
    service = record.get('mcp_service') or {}
    identity = record.get('control_identity') or {}
    if not isinstance(service, dict) or not isinstance(identity, dict):
        raise ExecutionCapabilityUnavailable(
            'registered execution identity is malformed; no job was submitted. '
            'Run `sb remote service status <remote>`', reason=RECORD_INVALID)
    if not isinstance(observed, dict) or type(observed.get('schema_version')) is not int or observed['schema_version'] != 1:
        raise ExecutionCapabilityUnavailable(
            'installed job capability schema is unavailable; no job was submitted',
            reason=CAPABILITY_MISSING)
    for field, expected in (('ownership_marker', service.get('ownership_marker')),
                            ('runtime_revision', service.get('runtime_revision')),
                            ('target_identity', identity.get('target_identity'))):
        if not isinstance(expected, str) or not re.fullmatch('[0-9a-f]{24}', expected):
            raise ExecutionCapabilityUnavailable(
                f'this registration has no valid {field}; no job was submitted. '
                'Run `sb remote service status <remote>`', reason=RECORD_INVALID)
        if observed.get(field) != expected:
            raise _identity_changed(field, observed.get(field))
    values = observed.get('capabilities')
    from sandbox.jobs.acceptance import CONTRACT as ACCEPTANCE_CONTRACT
    from sandbox.hosting.server_cli_dispatch import STACK_REF_CONTRACT
    from sandbox.commands.preview_server import CONTRACT as PREVIEW_CONTRACT
    from sandbox.hosting.publisher_proof import CONTRACT as PUBLISHER_PROOF_CONTRACT
    from sandbox.workspaces.staged_source import CAPABILITY_KEY, CONTRACT as STAGED_SOURCE_CONTRACT
    known = {'job.exec', 'job.execution-policy.v1', ACCEPTANCE_CONTRACT,
             'job.server-cli.v1', 'job.source-content.v1', STACK_REF_CONTRACT, PREVIEW_CONTRACT,
             PUBLISHER_PROOF_CONTRACT, STAGED_SOURCE_CONTRACT}
    if (observed.get('ok') is not True or not isinstance(values, list)
            or any(not isinstance(value, str) or value not in known for value in values)
            or len(set(values)) != len(values)
            or not {'job.exec', 'job.execution-policy.v1'}.issubset(values)):
        raise ExecutionCapabilityUnavailable(
            'the remote does not advertise the required job contracts; no job was submitted. '
            'Update the remote with `sb remote service migrate <remote>`', reason=CAPABILITY_MISSING)
    old = record.get('capabilities', [])
    if not isinstance(old, list) or any(not isinstance(value, str) for value in old):
        raise ExecutionCapabilityUnavailable('registered job capability metadata is malformed',
                                             reason=RECORD_INVALID)
    # Current discovery replaces known component claims. A prior installation
    # must not lend an absent contract to a downgraded/replaced service.
    staged = {STAGED_SOURCE_CONTRACT} & set(observed.get(CAPABILITY_KEY) or ())
    capabilities = sorted((set(old) - known) | set(values) | staged)
    if capabilities == old:
        return record
    from sandbox.core._remote import get_remote, put_remote
    try:
        saved = put_remote(name, _expected=record, capabilities=capabilities)
    except RuntimeError as error:
        # Two starts right after an update both learn the same; the first one wrote it.
        saved = get_remote(name, adopt_joined=False) if str(error) == 'remote_registration_changed' else None
        same = {**record, 'capabilities': capabilities, '_remote_name': name}
        if saved is None or {**saved, '_remote_name': name} != same:
            raise
    return {**saved, '_remote_name': name}
