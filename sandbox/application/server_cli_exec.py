"""Server-selected fixed host-exec jobs with retained original anonymous stdin."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import functools
import hashlib
import json
import math
from pathlib import Path
from types import SimpleNamespace
import re
import shlex
import subprocess
import time
import base64

from sandbox.application.server_cli import (ADMISSION_VERB, ServerCLIUnavailable, ServerCLIDeadlineExpired,
    read_current_server_owner, validate_target_metadata)
from sandbox.application.server_cli_targets import inspect_current_server_target
from sandbox.application.server_cli_exec_cause import (failure_cause, is_transient, tagged,
    with_running_services, with_stopped_result)
from sandbox.jobs.anonymous_input import capture_input
from sandbox.jobs.models import JobSubmission, SourceIdentity, validate_argv
from sandbox.transports.remote_jobs import RemoteJobTransportError

CONTRACT = 'job.server-cli.exec-stdin.v1'


class ServerCLIExecRefused(ServerCLIUnavailable):
    """A named refusal before acceptance: no job was accepted and nothing ran."""

    def __init__(self, code, message, *, reason=None, locator=None):
        if code not in REFUSAL_CODES:
            raise ValueError('unknown server exec refusal code')
        super().__init__(message)
        self.code = code
        # Optional closed sub-cause of a target refusal; ``code`` never changes.
        self.reason, self.locator = (target_reason(reason, locator) if code in TARGET_REASON_CODES
                                     else (None, None))


# Closed set: the server names one of these in its refusal (the receipt's
# existing ``code`` field), the controller shows it. Fixed text only, never
# stdin bytes, argv values or server paths.
TARGET_CHANGED = 'server_cli_exec_target_changed'
REFUSAL_CODES = frozenset({
    'host_exec_argv_invalid', 'host_exec_argv_too_large', 'host_exec_argv_unsafe',
    'host_exec_stdin_too_large', 'host_exec_stdin_timeout', 'host_exec_stdin_unavailable',
    'host_exec_stdin_mismatch', 'host_exec_unknown_service',
    'server_cli_exec_request_invalid', 'server_cli_exec_capability_unavailable',
    'server_cli_exec_identity_changed', 'server_cli_exec_deadline_expired',
    'server_cli_exec_target_unavailable', TARGET_CHANGED, 'server_cli_exec_refused',
    'host_server_target_evidence_unavailable', 'host_target_busy', 'host_target_invalid',
    'host_target_unverified'})
TARGET_CHANGE_ATTEMPTS = 3
# Outer codes that may carry a bounded ``reason`` (and, for a project file, a
# project-relative ``locator``) from sandbox.hosting.server_target_selection.
TARGET_REASON_CODES = frozenset({'host_server_target_evidence_unavailable',
    'server_cli_exec_target_unavailable', 'host_target_busy'})


def target_reason(reason, locator=None):
    from sandbox.hosting.server_target_selection import target_reason as closed
    return closed(reason, locator)


def refusal_reason(error):
    """``(reason, locator)`` a refusal carries inside the closed contract, else ``(None, None)``."""
    if type(error) is ServerCLIExecRefused:
        return error.reason, error.locator
    from sandbox.application.server_cli_targets import ServerTargetRefused
    if type(error) is ServerTargetRefused and error.code in TARGET_REASON_CODES:
        return target_reason(getattr(error, 'reason', None), getattr(error, 'locator', None))
    return None, None


def refusal_code(error):
    """The closed refusal code for a pre-acceptance failure, else the catch-all."""
    from sandbox.application.server_cli import ServerCLIDeadlineExpired
    from sandbox.application.server_cli_targets import ServerTargetRefused
    from sandbox.jobs.anonymous_input import AnonymousInputUnavailable
    if type(error) in (ServerCLIExecRefused, ServerTargetRefused) and error.code in REFUSAL_CODES:
        return error.code
    if isinstance(error, ServerCLIDeadlineExpired):
        return 'server_cli_exec_deadline_expired'
    if isinstance(error, AnonymousInputUnavailable):
        code = getattr(type(error), 'code', None)
        return code if code in REFUSAL_CODES else 'host_exec_stdin_unavailable'
    return 'server_cli_exec_unavailable'


def capture_contract_available():
    try:
        from sandbox.commands.host_exec import SERVER_CLI_EXEC_CAPTURE_VERSION
        from sandbox.application.server_cli_capture import prepare_server_cli_capture
        from sandbox.application.command_selection import selected_invocation
        selected = selected_invocation(['host', 'exec', '--exec-capture-artifacts',
            '--remote', 'capture-probe', '--service', 'capture-probe', '--', 'true'])
        return (exec_contract_available() and type(SERVER_CLI_EXEC_CAPTURE_VERSION) is int
                and SERVER_CLI_EXEC_CAPTURE_VERSION == 1 and callable(prepare_server_cli_capture)
                and selected is not None and selected.command == ('host', 'exec'))
    except (ImportError, ValueError):
        return False


def exec_contract_available():
    """Only assembled receiver handlers; never infer readiness from a snapshot."""
    import argparse
    import inspect
    try:
        from sandbox.commands.jobs_runtime import configure_start_parser
        from sandbox.commands.host_exec import _execution_scope, SERVER_CLI_EXEC_BINDING_VERSION
        from sandbox.hosting.server_cli_target import OwnerHostTarget, require_owner_target
        from sandbox.hosting.server_target_selection import read_owner_exec_selection
        from sandbox.application.server_cli_targets import installed_inspector
        parser = argparse.ArgumentParser(add_help=False)
        configure_start_parser(parser)
        return ('--server-cli-exec-selector' in parser._option_string_actions
            and type(SERVER_CLI_EXEC_BINDING_VERSION) is int and SERVER_CLI_EXEC_BINDING_VERSION == 1
            and callable(_execution_scope) and isinstance(OwnerHostTarget, type)
            and callable(require_owner_target) and callable(installed_inspector())
            and 'expected_selector_digest' in inspect.signature(read_owner_exec_selection).parameters)
    except (ImportError, ValueError, ServerCLIUnavailable):
        return False


def _exec_argv(argv):
    from sandbox.services.redaction import require_safe_argv, RedactionError
    from sandbox.hosting.host_exec import SERVER_ARGV_MAX_BYTES, SERVER_ARGV_MAX_ITEMS
    try:
        values = validate_argv(tuple(argv))
    except (ValueError, TypeError):
        raise ServerCLIExecRefused('host_exec_argv_invalid', 'server exec command is not a valid argv') from None
    if (len(values) > SERVER_ARGV_MAX_ITEMS
            or sum(len(value.encode()) + 1 for value in values) > SERVER_ARGV_MAX_BYTES):
        raise ServerCLIExecRefused('host_exec_argv_too_large', 'server exec command exceeds its bounded argv')
    try:
        require_safe_argv(values)
    except RedactionError:
        raise ServerCLIExecRefused('host_exec_argv_unsafe', 'server exec command carries a secret-shaped value') from None
    return values


def remaining_deadline(value):
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if parsed.utcoffset() is None:
            raise ValueError()
        remaining = (parsed - datetime.now(timezone.utc)).total_seconds()
        if not math.isfinite(remaining) or remaining > 3600:
            raise ValueError()
        if remaining <= 0:
            raise ServerCLIDeadlineExpired('original server exec deadline is expired')
        return remaining
    except (AttributeError, TypeError, ValueError):
        raise ServerCLIUnavailable('original server exec deadline is expired or invalid') from None


def _selector(value):
    if not isinstance(value, str) or len(value.encode()) > 8192:
        raise ServerCLIUnavailable('server exec selector is invalid')
    def object_fields(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError()
        return result
    try:
        result = json.loads(value, object_pairs_hook=object_fields)
        if not isinstance(result, dict):
            raise ValueError()
    except (TypeError, ValueError):
        raise ServerCLIUnavailable('server exec selector is invalid') from None
    fields = {'schema_version', 'origin_remote_name', 'target', 'name', 'environment',
        'selector_digest', 'service', 'target_identity', 'ownership_marker', 'runtime_revision',
        'deadline_at', 'target_metadata', 'stdin_sha256', 'stdin_size'}
    if set(result) - fields == {'output_contract'}:
        output_contract = result.pop('output_contract')
    else:
        output_contract = 'utf8.v1'
    if (set(result) != fields or not isinstance(output_contract, str) or output_contract not in {'utf8.v1', 'artifact.v1'}
            or type(result['schema_version']) is not int or result['schema_version'] != 1
            or not isinstance(result['selector_digest'], str)
            or re.fullmatch(r'sha256:[0-9a-f]{64}', result['selector_digest']) is None
            or not isinstance(result['service'], str)
            or re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}', result['service']) is None
            or not isinstance(result['stdin_sha256'], str)
            or re.fullmatch(r'[0-9a-f]{64}', result['stdin_sha256']) is None
            or type(result['stdin_size']) is not int or not 0 <= result['stdin_size'] <= 1 << 20):
        raise ServerCLIUnavailable('server exec selector fields are invalid')
    result['target_metadata'] = validate_target_metadata(result['target_metadata'])
    result['output_contract'] = output_contract
    remaining_deadline(result['deadline_at'])
    return result


def receive_server_cli_exec(args, *, stdin_fd):
    """Linux owner admission. No controller source path or serialized grant."""
    from sandbox.application.context import durable_job_dependencies
    from sandbox.config.facade import project_identity
    from sandbox.config.runtime import resolve_execution_policy
    from sandbox.remote_runtime.verdict import strict_requested
    if not exec_contract_available():
        raise ServerCLIExecRefused('server_cli_exec_capability_unavailable',
                                   'installed fixed server exec handlers are not assembled')
    if (getattr(args, 'server_cli', False) is not True or not getattr(args, 'local', False)
            or getattr(args, 'remote', None) is not None
            or not isinstance(getattr(args, 'request_id', None), str)
            or re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,63}', args.request_id) is None
            or getattr(args, 'parent_job_id', None) is not None):
        raise ServerCLIExecRefused('server_cli_exec_request_invalid',
                                   'server exec requires the original fixed local job request')
    command = list(getattr(args, 'command', ()) or ())
    if command[:1] == ['--']:
        command = command[1:]
    command = _exec_argv(command)
    from sandbox.hosting.host_exec import (SERVER_MIN_RUN_SECONDS, SERVER_POST_COMMAND_SECONDS,
        SERVER_STDIN_INTAKE_SECONDS)
    try:
        selector = _selector(getattr(args, 'server_cli_exec_selector', None))
    except ServerCLIDeadlineExpired:
        raise
    except ServerCLIUnavailable:
        raise ServerCLIExecRefused('server_cli_exec_request_invalid', 'server exec selector is invalid') from None
    if selector['output_contract'] == 'artifact.v1' and not capture_contract_available():
        raise ServerCLIExecRefused('server_cli_exec_capability_unavailable',
                                   'installed binary exec capture is not assembled')
    owner = read_current_server_owner()
    for field in ('target_identity', 'ownership_marker', 'runtime_revision'):
        if selector[field] != getattr(owner, field):
            raise ServerCLIExecRefused('server_cli_exec_identity_changed', 'server exec receiver identity changed')
    def observe():
        from sandbox.hosting.target_resolution import TargetRefusal
        try:
            value = inspect_current_server_target(origin_remote_name=selector['origin_remote_name'],
                target=selector['target'], name=selector['name'], environment=selector['environment'])
        except TargetRefusal as refusal:
            code = getattr(refusal, 'code', None)
            raise ServerCLIExecRefused(code if code in {'host_server_target_evidence_unavailable',
                'host_target_busy', 'host_target_invalid', 'host_target_unverified'}
                else 'server_cli_exec_target_unavailable',
                'server exec target evidence is unavailable or busy',
                reason=getattr(refusal, 'reason', None), locator=getattr(refusal, 'locator', None)) from None
        except ServerCLIUnavailable:
            raise
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            # Before acceptance, so a refusal. Left alone, the sender would get
            # no receipt and could not tell whether a job was accepted.
            raise ServerCLIExecRefused('server_cli_exec_target_unavailable',
                'server exec target could not be read', reason='probe_failed') from None
        if any(value[field] != getattr(owner, field) for field in
               ('target_identity', 'ownership_marker', 'runtime_revision')):
            raise ServerCLIExecRefused('server_cli_exec_identity_changed', 'server exec receiver identity changed')
        if (value['selector_digest'] != selector['selector_digest']
                or not any(item['name'] == selector['service'] and item['index'] == 1 for item in value['services'])):
            raise ServerCLIExecRefused(TARGET_CHANGED, 'server exec target changed before acceptance')
        return value
    snapshot = observe()
    with capture_input(stdin_fd, timeout_seconds=min(SERVER_STDIN_INTAKE_SECONDS,
                                                     remaining_deadline(selector['deadline_at']))) as original_input:
        if (original_input.binding['sha256'] != selector['stdin_sha256']
                or original_input.binding['size'] != selector['stdin_size']):
            raise ServerCLIExecRefused('host_exec_stdin_mismatch',
                                       'original stdin was incomplete or changed in transit')
        if read_current_server_owner() != owner:
            raise ServerCLIExecRefused('server_cli_exec_identity_changed', 'server exec receiver identity changed')
        if observe() != snapshot:
            raise ServerCLIExecRefused(TARGET_CHANGED, 'server exec target changed during original stdin intake')
        seconds = int(remaining_deadline(selector['deadline_at']))
        if seconds < 1:
            raise ServerCLIExecRefused('server_cli_exec_deadline_expired',
                                       'original server exec deadline expired before acceptance')
        # No job effect is dispatched while admission waits, and this process
        # keeps the only descriptor, so a busy slot is waited for (same job,
        # same request) rather than refused. Leave the command its minimum run
        # plus the kill grace and lease release inside the original deadline.
        original_input.hold_for_admission(max(0, seconds - SERVER_POST_COMMAND_SECONDS
                                              - max(SERVER_MIN_RUN_SECONDS, seconds // 4)))
        root = snapshot['source_dir']
        # These identities name the receiver's measured child root. The original
        # source commit and retained target selector remain separate bindings.
        canonical = project_identity({'root': root})
        policy = resolve_execution_policy({}, workspace='server-exec', execution_profile='exec', timeout_seconds=seconds)
        provenance = dict(policy.provenance or {})
        provenance.update({'server_cli.target_identity': owner.target_identity,
            'server_cli.ownership_marker': owner.ownership_marker, 'server_cli.runtime_revision': owner.runtime_revision,
            'server_cli.remote_name': selector['origin_remote_name'],
            'server_cli.target_metadata': json.dumps(selector['target_metadata'], sort_keys=True, separators=(',', ':')),
            'server_cli.target_selector_digest': snapshot['selector_digest'],
            'server_cli.exec_service': selector['service'],
            'server_cli.exec_target': snapshot['project'] + '/' + snapshot['environment'],
            'server_cli.output_contract': selector['output_contract'],
            'server_cli.target_snapshot': json.dumps({key: value for key, value in snapshot.items() if key != 'ok'},
                sort_keys=True, separators=(',', ':')),
            'server_cli.absolute_deadline_at': selector['deadline_at'],
            'server_cli.stdin_sha256': original_input.binding['sha256'],
            'server_cli.stdin_size': str(original_input.binding['size'])})
        argv = ([owner.executable] + (['--strict-runtime'] if strict_requested() else []) +
            ['host', 'exec', '--remote', selector['origin_remote_name'], '--target',
             snapshot['project'] + '/' + snapshot['environment'], '--service', selector['service'],
             '--timeout', str(seconds), '--json'] +
             (['--exec-capture-artifacts'] if selector['output_contract'] == 'artifact.v1' else []) + ['--', *command])
        submission = JobSubmission(kind='server-cli', project_root=root, project_identity=canonical['identity'],
            target_kind='local', workspace_label='server-exec', argv=tuple(argv),
            deadline_seconds=policy.deadline_seconds,
            source=SourceIdentity('sha256:' + hashlib.sha256(str(Path(root).resolve()).encode()).hexdigest(), snapshot['source_commit']),
            request_id=args.request_id, execution_profile=policy.execution_profile, output_profile='full',
            deadline_source=policy.deadline_source, deadline_reminder=policy.deadline_reminder,
            stall_seconds=policy.stall_seconds, cancel_grace_seconds=policy.cancel_grace_seconds,
            cancel_on_stall=policy.cancel_on_stall, cleanup_policy=policy.cleanup_policy,
            execution_policy_provenance=provenance)
        receipt = durable_job_dependencies()['job_service'].submit(submission, anonymous_input=original_input)
        return {**receipt, 'request_id': args.request_id,
                'selector_digest': snapshot['selector_digest']}


class ServerCLIExecAcceptanceUnknown(RuntimeError):
    code = 'acceptance_unknown'
    def __init__(self, request_id, *, expected=None, cause=None):
        self.request_id = request_id
        self.exec_step, self.exec_cause = 'submit', cause
        # What the ledger said about this request; see recover_server_cli_exec_acceptance.
        self.lookup = None
        # What the one submission bound (remote, selector digest, provenance and
        # source). Only a ledger row carrying exactly these may recover it.
        self.expected = expected
        super().__init__('server exec acceptance is unknown; retain this request and inspect the server ledger before any replay')


class ServerCLIExecObservationUnavailable(RuntimeError):
    code = 'server_cli_exec_observation_unavailable'
    def __init__(self, receipt, *, step=None, cause=None, lifecycle=None):
        # Which read failed and why (server_cli_exec_cause), and the job's state
        # when that much was proven.
        self.exec_step, self.exec_cause, self.lifecycle = step, cause, lifecycle
        self.job_id = receipt.get('job_id') if isinstance(receipt, dict) else None
        self.request_id = receipt.get('request_id') if isinstance(receipt, dict) else None
        super().__init__('original server exec is retained; its current result could not be validated, so do not replay it')


def _transport(remote_name, record):
    from sandbox.core import _remote
    from sandbox.transports.remote_jobs import RemoteJobTransport
    return RemoteJobTransport(deploy=None, ssh_run=_remote.ssh_run,
        remote_lookup=lambda name: record if name == remote_name else None, remote_sb_path=_remote.remote_sb_path)


def read_exec_capabilities_beside(remote_name, record):
    """Start the server's capability read; submission waits for it with ``installed``."""
    from sandbox.application.server_cli_result_wait import read_beside
    return read_beside(lambda: _transport(remote_name, record).control(
        remote_name, ['job-capabilities'], timeout=15))


def _capability_answer(remote_name, record, installed, remaining):
    """The server's capability answer; one transient transport failure is read again."""
    def read():
        return _transport(remote_name, record).control(
            remote_name, ['job-capabilities'], timeout=min(15, remaining()))
    try:
        return read() if installed is None else installed()
    except RemoteJobTransportError as error:
        if not is_transient(error):
            raise
    return read()


def _says_what_was_sent(submit):
    """Prove on every exception whether a request may have reached the server."""
    @functools.wraps(submit)
    def run(*args, **options):
        sending = SimpleNamespace(maybe=False, step='submit')
        try:
            return submit(*args, sending=sending, **options)
        except BaseException as error:
            if not sending.maybe:
                error.nothing_sent = True
            if not hasattr(error, 'exec_step'):
                error.exec_step = sending.step
            raise
    return run


@_says_what_was_sent
def submit_server_cli_exec(remote_name, *, snapshot, service, argv, stdin_fd, request_id,
                           timeout_seconds=300, output_mode='artifact', reobserve=None, installed=None,
                           registration=None, stdin_wait_seconds=None, sending=None):
    """Send original stdin by FD, without a controller checkout or secret source.

    ``stdin_wait_seconds`` replaces the default wait for the first byte of
    stdin; the whole intake keeps its own bound.

    ``reobserve`` (optional) returns a fresh target snapshot. It is used only
    after the server explicitly refused with ``server_cli_exec_target_changed``:
    that refusal proves no job was accepted, so the same request id is sent
    again with the same retained stdin, bounded by the original deadline.

    ``installed`` (optional) is ``read_exec_capabilities_beside``'s answer, and
    ``registration`` the record both it and ``snapshot`` were read with. That
    observation authenticated the target's identity, so it is not read a second
    time. It proves nothing about another machine: if the alias names a
    different endpoint or pin by now, this refuses before any stdin leaves.

    An exception that carries ``nothing_sent`` proves that no request reached
    the server, or that the server explicitly refused the last one. ``sending``
    is the decorator's record of that.
    """
    import os
    from sandbox.core import _remote
    from sandbox.resources.context import authenticated_target_identity
    from sandbox.application.server_cli_registration import same_registration
    from sandbox.application.server_cli_targets import validate_target_snapshot
    from sandbox.services.process import BoundedProcessRunner
    from sandbox.remote_runtime.verdict import strict_requested
    from sandbox.hosting.host_exec import (SERVER_POST_COMMAND_SECONDS, SERVER_STDIN_INTAKE_SECONDS,
        STDIN_FIRST_BYTE_SECONDS, SERVER_WIRE_MAX_BYTES, TIMEOUT_MIN, named_refusal, named_refusal_reason)
    if (not isinstance(output_mode, str) or output_mode not in {'artifact', 'utf8'} or type(timeout_seconds) is not int or not 1 <= timeout_seconds <= 3600
            or not isinstance(request_id, str) or re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,63}', request_id) is None
            or not isinstance(service, str) or re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}', service) is None
            or (reobserve is not None and not callable(reobserve))):
        raise ServerCLIExecRefused('server_cli_exec_request_invalid', 'server exec request is invalid')
    sending.step = 'identity'
    values = _exec_argv(argv)
    # The server clamps the command to what is left after its kill grace and
    # lease release, so reserve those here: the command keeps the requested
    # timeout less only the time spent before acceptance.
    deadline = datetime.now(timezone.utc) + timedelta(
        seconds=min(timeout_seconds + SERVER_POST_COMMAND_SECONDS, 3600))
    def remaining():
        return remaining_deadline(deadline.isoformat())
    identity = (authenticated_target_identity(remote_name, budget_seconds=min(15, remaining()),
                                              verb=ADMISSION_VERB)
                if installed is None else snapshot)
    record = _remote.get_remote(remote_name, budget_seconds=min(15, remaining()))
    if (not isinstance(record, dict) or record.get('joined') is not True
            or record.get('control_transport') != 'tailscale'):
        raise ServerCLIUnavailable('server exec requires the admitted joined Tailnet target')
    if installed is not None and not same_registration(registration, record):
        raise ServerCLIExecRefused('server_cli_exec_identity_changed',
                                   'the remote registration changed; no job was submitted')
    binding = record.get('mcp_service') or {}
    owner = SimpleNamespace(target_identity=identity['target_identity'],
        ownership_marker=binding.get('ownership_marker'), runtime_revision=binding.get('runtime_revision'))
    validate_target_snapshot(snapshot, owner=owner, origin_remote_name=remote_name)
    sending.step = 'capability'
    try:
        installed = _capability_answer(remote_name, record, installed, remaining)
    except RemoteJobTransportError as error:
        raise tagged(ServerCLIExecRefused('server_cli_exec_capability_unavailable',
            'installed server exec capability could not be observed; no job was submitted'),
            failure_cause(error)) from None
    if (not isinstance(installed, dict) or installed.get('ok') is not True
            or any(installed.get(field) != getattr(owner, field) for field in
                   ('target_identity', 'ownership_marker', 'runtime_revision'))):
        raise tagged(ServerCLIExecRefused('server_cli_exec_capability_unavailable',
            'installed server exec contract is unavailable or changed'), 'runtime_changed')
    if (not isinstance(installed.get('server_exec_capabilities'), list)
            or installed['server_exec_capabilities'] != [CONTRACT]):
        raise tagged(ServerCLIExecRefused('server_cli_exec_capability_unavailable',
            'installed server exec contract is unavailable or changed'), 'contract_missing')
    if output_mode == 'artifact':
        from sandbox.application.server_cli_capture import CONTRACT as CAPTURE_CONTRACT
        if installed.get('server_exec_capture_capabilities') != [CAPTURE_CONTRACT]:
            raise tagged(ServerCLIExecRefused('server_cli_exec_capability_unavailable',
                'installed binary capture contract is unavailable; no job was submitted'), 'contract_missing')
    sending.step = 'target'
    if not any(item['name'] == service and item['index'] == 1 for item in snapshot['services']):
        raise with_running_services(ServerCLIExecRefused('host_exec_unknown_service',
            'selected owner service has no unique running first container'), snapshot)
    label = snapshot['project'] + '/' + snapshot['environment']
    sending.step = 'stdin'
    with capture_input(stdin_fd, timeout_seconds=min(SERVER_STDIN_INTAKE_SECONDS, remaining()),
                       first_byte_seconds=stdin_wait_seconds or STDIN_FIRST_BYTE_SECONDS) as original_input:
        for attempt in range(1, TARGET_CHANGE_ATTEMPTS + 1):
            sending.step = 'target'
            if attempt > 1:
                # The explicit refusal proved nothing was accepted. Observe the
                # target again; it must still be the same target and service.
                try:
                    snapshot = reobserve(budget_seconds=max(1, min(45, remaining() - 5)))
                except ServerCLIExecRefused:
                    raise
                except Exception as error:
                    # The last send was refused and nothing was sent since, so a
                    # failed re-observation is still "not accepted".
                    raise tagged(ServerCLIExecRefused('server_cli_exec_target_unavailable',
                        'server exec target could not be observed again'), failure_cause(error)) from None
                validate_target_snapshot(snapshot, owner=owner, origin_remote_name=remote_name)
                if snapshot['project'] + '/' + snapshot['environment'] != label:
                    raise ServerCLIExecRefused(TARGET_CHANGED, 'server exec target selection changed')
                if not any(item['name'] == service and item['index'] == 1 for item in snapshot['services']):
                    raise with_running_services(ServerCLIExecRefused('host_exec_unknown_service',
                        'selected owner service has no unique running first container'), snapshot)
                if remaining() < SERVER_POST_COMMAND_SECONDS + TIMEOUT_MIN + 15:
                    # Re-observation used the time a resend needs; nothing was sent.
                    raise ServerCLIExecRefused('server_cli_exec_deadline_expired',
                                               'too little of the original deadline is left to resend')
            selector = {'schema_version': 1, 'origin_remote_name': remote_name,
                'target': snapshot['project'] + '/' + snapshot['environment'], 'name': None,
                'environment': snapshot['environment'], 'selector_digest': snapshot['selector_digest'],
                'service': service, 'target_identity': owner.target_identity,
                'ownership_marker': owner.ownership_marker, 'runtime_revision': owner.runtime_revision,
                'deadline_at': deadline.isoformat(),
                'output_contract': 'artifact.v1' if output_mode == 'artifact' else 'utf8.v1',
                'target_metadata': validate_target_metadata({key: record[key] for key in
                    ('origin_ipv4', 'origin_ipv6', 'front_door', 'mcp_port') if key in record}),
                'stdin_sha256': original_input.binding['sha256'], 'stdin_size': original_input.binding['size']}
            expected = {'server_cli.target_identity': owner.target_identity,
                'server_cli.ownership_marker': owner.ownership_marker, 'server_cli.runtime_revision': owner.runtime_revision,
                'server_cli.remote_name': remote_name, 'server_cli.target_selector_digest': snapshot['selector_digest'],
                'server_cli.exec_service': service, 'server_cli.exec_target': snapshot['project'] + '/' + snapshot['environment'],
                'server_cli.output_contract': selector['output_contract'],
                'server_cli.stdin_sha256': original_input.binding['sha256'],
                'server_cli.stdin_size': str(original_input.binding['size']),
                'server_cli.absolute_deadline_at': deadline.isoformat()}
            expected_source = {'commit': snapshot['source_commit'],
                'identity': 'sha256:' + hashlib.sha256(snapshot['source_dir'].encode()).hexdigest()}
            def unknown(cause):
                return ServerCLIExecAcceptanceUnknown(request_id, cause=cause, expected={'remote_name': remote_name,
                    'selector_digest': snapshot['selector_digest'], 'provenance': dict(expected),
                    'source': dict(expected_source)})
            command = (['--strict-runtime'] if strict_requested() else []) + [
                'job-start', '--local', '--server-cli', '--request-id', request_id,
                '--server-cli-exec-selector', json.dumps(selector, sort_keys=True, separators=(',', ':')),
                '--', *values]
            # The word the capability read just ran with, when there is one: the
            # remote shell expands it, so no round trip asks for the path first.
            offer = getattr(_remote.remote_sb_path, 'shell_word', None)
            word = offer(record) if callable(offer) else None
            wire = ((word if isinstance(word, str) else shlex.quote(_remote.remote_sb_path(record)))
                    + ' ' + shlex.join(command))
            if len(wire.encode()) > SERVER_WIRE_MAX_BYTES:
                # Quoting can grow a command under the argv bound past what the
                # remote shell takes as one argument. Nothing was sent.
                raise ServerCLIExecRefused('host_exec_argv_too_large',
                                           'quoted server exec command exceeds the remote command-line bound')
            ssh = _remote.ssh_command_args(record, wire, multiplex=False)
            # Every send starts at the first retained byte: an earlier refused
            # send left the shared offset at the end of input.
            os.lseek(original_input.fileno(), 0, os.SEEK_SET)
            sending.maybe, sending.step = True, 'submit'
            result = BoundedProcessRunner(max_output=65536, terminate_on_output_limit=True).run(tuple(ssh),
                env={'HOME': str(Path.home()), 'PATH': '/usr/bin:/bin:/usr/sbin:/sbin', 'LANG': 'C.UTF-8'},
                stdin=original_input.fileno(), timeout=remaining())
            if result.termination_reason is not None or result.stdout_truncated or result.stderr_truncated:
                raise unknown('submit_timeout' if result.termination_reason == 'timeout' else 'connection_lost'
                              if result.termination_reason is not None else 'reply_unreadable')
            try:
                receipt = json.loads(result.stdout)
            except (ValueError, TypeError):
                raise unknown('connection_lost' if result.returncode == 255 else 'receiver_failed'
                              if result.returncode else 'reply_unreadable') from None
            if (isinstance(receipt, dict) and receipt.get('ok') is False
                    and receipt.get('status') == 'refused' and 'job_id' not in receipt):
                # An explicit refusal: the server accepted nothing. A server
                # older than named refusals sends only the catch-all.
                sending.maybe = False
                refused = named_refusal(receipt, REFUSAL_CODES)
                if (refused != TARGET_CHANGED or reobserve is None or attempt == TARGET_CHANGE_ATTEMPTS
                        or remaining() < SERVER_POST_COMMAND_SECONDS + TIMEOUT_MIN + 15):
                    # Protocol 29 servers may name a closed sub-cause; older
                    # ones send none and this stays (None, None).
                    reason, locator = named_refusal_reason(receipt, refused)
                    raise ServerCLIExecRefused(refused, 'installed server exec refused before job acceptance',
                                               reason=reason, locator=locator)
                continue
            if (result.returncode or not isinstance(receipt, dict) or receipt.get('ok') is not True
                    or receipt.get('request_id') != request_id or receipt.get('selector_digest') != snapshot['selector_digest']
                    or not isinstance(receipt.get('job_id'), str) or re.fullmatch(r'[0-9a-f]{32}', receipt['job_id']) is None):
                raise unknown('receiver_failed' if result.returncode else 'reply_mismatch')
            retained_policy = receipt.get('execution_policy')
            proof = retained_policy.get('provenance') if isinstance(retained_policy, dict) else None
            source = receipt.get('source')
            if (not isinstance(proof, dict) or any(proof.get(key) != value for key, value in expected.items())
                    or not isinstance(source, dict) or source.get('commit') != expected_source['commit']
                    or source.get('identity') != expected_source['identity']):
                raise unknown('reply_mismatch')
            return receipt
    raise ServerCLIExecRefused(TARGET_CHANGED, 'server exec target kept changing before acceptance')


ACCEPTANCE_LOOKUP_SECONDS = 15


def recover_server_cli_exec_acceptance(remote_name, unknown, *, budget_seconds=ACCEPTANCE_LOOKUP_SECONDS):
    """The original job's receipt from the server ledger, else None. Read-only.

    For a submission whose receipt was lost, list recent server-cli jobs once
    and read the status of the one row carrying this exact request_id. Return a
    receipt only if exactly one row matches and its retained provenance and
    source equal what this client submitted. Never resubmits and never falls
    back to the controller. The budget is checked against both clocks, because
    the monotonic clock stops while a Mac sleeps.

    ``unknown.lookup`` says what the ledger showed: ``no_match``, ``ambiguous``,
    ``mismatch`` or, when it could not be read, ``failed``.
    """
    from sandbox.core import _remote
    from sandbox.application.server_cli import KIND
    from sandbox.transports.remote_jobs import RemoteJobTransport
    unknown.lookup = 'failed'
    request_id = getattr(unknown, 'request_id', None)
    expected = getattr(unknown, 'expected', None)
    if not isinstance(request_id, str) or not request_id or not isinstance(expected, dict):
        return None
    proof, source, digest = expected.get('provenance'), expected.get('source'), expected.get('selector_digest')
    if (expected.get('remote_name') != remote_name or not isinstance(proof, dict) or not proof
            or not isinstance(source, dict) or not isinstance(digest, str)
            or proof.get('server_cli.target_selector_digest') != digest
            or proof.get('server_cli.remote_name') != remote_name):
        return None
    wall_stop, clock_stop = time.time() + budget_seconds, time.monotonic() + budget_seconds
    def remaining():
        value = min(wall_stop - time.time(), clock_stop - time.monotonic())
        if value <= 0:
            raise TimeoutError('acceptance lookup budget is spent')
        return value
    try:
        record = _remote.get_remote(remote_name, budget_seconds=remaining())
        if (not isinstance(record, dict) or record.get('joined') is not True
                or record.get('control_transport') != 'tailscale'):
            return None
        transport = RemoteJobTransport(deploy=None, ssh_run=_remote.ssh_run,
            remote_lookup=lambda name: record if name == remote_name else None,
            remote_sb_path=_remote.remote_sb_path)
        page = transport.control(remote_name, ['job-list', '--limit', '50', '--kind', KIND],
                                 timeout=remaining())
        rows = page.get('jobs') if isinstance(page, dict) and page.get('ok') is True else None
        if not isinstance(rows, list):
            return None
        matches = [row for row in rows if isinstance(row, dict) and row.get('request_id') == request_id]
        if len(matches) != 1:
            unknown.lookup = 'ambiguous' if matches else 'no_match'
            return None
        row = matches[0]
        job_id = row.get('job_id')
        if (row.get('kind') != KIND or not isinstance(job_id, str)
                or re.fullmatch(r'[0-9a-f]{32}', job_id) is None
                or row.get('source_commit', source.get('commit')) != source.get('commit')
                or row.get('source_identity', source.get('identity')) != source.get('identity')):
            unknown.lookup = 'mismatch'
            return None
        state = transport.control(remote_name, ['job-status', job_id], timeout=remaining())
        remaining()
        if not isinstance(state, dict) or not isinstance(state.get('execution_policy_provenance_json'), str):
            return None
        retained = json.loads(state['execution_policy_provenance_json'])
        if (state.get('ok') is not True or state.get('job_id') != job_id
                or state.get('request_id') != request_id or state.get('kind') != KIND
                or state.get('target_kind') != 'local' or not isinstance(retained, dict)
                or any(retained.get(key) != value for key, value in proof.items())
                or state.get('source_commit') != source.get('commit')
                or state.get('source_identity') != source.get('identity')):
            unknown.lookup = 'mismatch'
            return None
    except Exception:
        return None
    return {'ok': True, 'job_id': job_id, 'request_id': request_id, 'selector_digest': digest,
            'source': dict(source), 'execution_policy': {'provenance': retained}}


def read_server_cli_exec_result(remote_name, receipt, *, budget_seconds=15, wait_seconds=0,
                                registration=None):
    """One bounded retained observation, never child-stdio streaming or replay.

    ``wait_seconds`` lets the server hold the first output read until the job
    prints its result, which it does last. The job's status still decides.
    That hold has its own share of the budget, so the status and an ordinary
    output read always have time left.
    ``registration`` is the record this same command authenticated before it
    submitted. While the alias still names that endpoint and machine, its pin is
    the identity; otherwise the identity is authenticated again.
    """
    from sandbox.core import _remote
    from sandbox.application.server_cli_registration import pinned_machine, same_registration
    from sandbox.application.server_cli_result_wait import EarlyResult
    from sandbox.resources.context import authenticated_target_identity
    from sandbox.resources.host_memory.remote import RemoteProtocolError
    reading = SimpleNamespace(step='receipt', cause='record_mismatch', lifecycle=None)
    if (not isinstance(receipt, dict) or not isinstance(receipt.get('job_id'), str)
            or re.fullmatch(r'[0-9a-f]{32}', receipt['job_id']) is None
            or not isinstance(receipt.get('request_id'), str)
            or isinstance(budget_seconds, bool) or not isinstance(budget_seconds, (int, float))
            or not math.isfinite(budget_seconds) or not 0 < budget_seconds <= 300):
        raise ServerCLIExecObservationUnavailable(receipt)
    policy = receipt.get('execution_policy')
    proof = policy.get('provenance') if isinstance(policy, dict) else None
    if (not isinstance(proof, dict) or proof.get('server_cli.remote_name') != remote_name
            or proof.get('server_cli.target_selector_digest') != receipt.get('selector_digest')
            or not isinstance(receipt.get('selector_digest'), str)
            or re.fullmatch(r'sha256:[0-9a-f]{64}', receipt['selector_digest']) is None):
        raise ServerCLIExecObservationUnavailable(receipt)
    deadline = time.monotonic() + budget_seconds
    def remaining():
        value = deadline - time.monotonic()
        if value <= 0:
            raise ServerCLIExecObservationUnavailable(receipt, cause='remote_budget_exhausted')
        return value
    try:
        reading.step, reading.cause = 'identity', 'registration_changed'
        record = (_remote.get_remote(remote_name, budget_seconds=remaining())
                  if registration is not None else None)
        if same_registration(registration, record):
            target_identity = pinned_machine(record)
        else:
            target_identity = authenticated_target_identity(
                remote_name, budget_seconds=remaining(), verb=ADMISSION_VERB)['target_identity']
            record = _remote.get_remote(remote_name, budget_seconds=remaining())
        if (not isinstance(record, dict) or record.get('joined') is not True
                or record.get('control_transport') != 'tailscale'
                or target_identity != proof.get('server_cli.target_identity')
                or (record.get('mcp_service') or {}).get('ownership_marker') != proof.get('server_cli.ownership_marker')):
            raise ServerCLIExecObservationUnavailable(receipt)
        reading.step, reading.cause = 'job', 'record_mismatch'
        transport = _transport(remote_name, record)
        output = ['job-output', receipt['job_id'], '--stream', 'stdout', '--encoding', 'base64', '--max-bytes', '65536']
        def control(argv, limit=None):
            return transport.control(remote_name, argv, timeout=remaining() if limit is None else limit)
        early = EarlyResult(control, receipt['job_id'], output, wait_seconds, remaining) if wait_seconds else None
        state = transport.control(remote_name, ['job-status', receipt['job_id']], timeout=remaining())
        if not isinstance(state, dict):
            raise ServerCLIExecObservationUnavailable(receipt)
        retained = json.loads(state.get('execution_policy_provenance_json') or '{}')
        source = receipt.get('source')
        if (state.get('ok') is not True or state.get('job_id') != receipt['job_id']
                or state.get('request_id') != receipt['request_id'] or state.get('kind') != 'server-cli'
                or state.get('target_kind') != 'local' or not isinstance(source, dict)
                or state.get('source_identity') != source.get('identity')
                or state.get('source_commit') != source.get('commit') or retained != proof):
            raise ServerCLIExecObservationUnavailable(receipt)
        lifecycle = state.get('lifecycle')
        if lifecycle not in {'accepted', 'queued', 'running', 'cancelling',
                             'succeeded', 'failed', 'timed_out', 'cancelled', 'interrupted'}:
            raise ServerCLIExecObservationUnavailable(receipt)
        result = {'ok': True, 'job_id': receipt['job_id'], 'request_id': receipt['request_id'],
            'status': lifecycle, 'receipt': receipt, 'result': None}
        if lifecycle in {'accepted', 'queued', 'running', 'cancelling'}:
            return result
        reading.step, reading.cause, reading.lifecycle = 'output', 'result_incomplete', lifecycle
        if state.get('termination_reason') == 'anonymous_stdin_capacity_unavailable':
            return {**result, 'result': {'ok': False, 'code': 'anonymous_stdin_capacity_unavailable',
                'exit_code': 1, 'error': 'no job effect was dispatched: no server job slot became free '
                'before the deadline, so nothing ran; retry when running jobs finish or raise --timeout'}}
        chunks, cursor, seen, total = [], None, set(), 0
        for _page in range(256):
            page = (early.page if cursor is None and early is not None and early.page is not None else
                    control(output if cursor is None else [*output, '--cursor', cursor]))
            if (not isinstance(page, dict) or page.get('ok') is not True or page.get('job_id') != receipt['job_id']
                    or page.get('stream') != 'stdout' or page.get('encoding') != 'base64'
                    or type(page.get('has_more')) is not bool or not isinstance(page.get('data'), str)):
                raise ServerCLIExecObservationUnavailable(receipt)
            chunk = base64.b64decode(page['data'], validate=True)
            if len(chunk) > 65536 or type(page.get('bytes_read')) is not int or page['bytes_read'] != len(chunk):
                raise ServerCLIExecObservationUnavailable(receipt)
            total += len(chunk)
            if total > 16 * 1024 * 1024:
                raise ServerCLIExecObservationUnavailable(receipt)
            chunks.append(chunk)
            if not page['has_more']:
                break
            cursor = page.get('cursor')
            if not isinstance(cursor, str) or not cursor or cursor in seen:
                raise ServerCLIExecObservationUnavailable(receipt)
            seen.add(cursor)
        else:
            raise ServerCLIExecObservationUnavailable(receipt)
        if not total and lifecycle != 'succeeded':
            # The job ended without printing a result: reading again never helps.
            return with_stopped_result(result, state)
        outcome = json.loads(b''.join(chunks))
        if (not isinstance(outcome, dict) or type(outcome.get('ok')) is not bool
                or not isinstance(outcome.get('code'), str) or type(state.get('exit_code')) is not int):
            raise ServerCLIExecObservationUnavailable(receipt)
        if outcome.get('ok') is False and 'exit_code' not in outcome and isinstance(outcome.get('error'), str):
            if state['exit_code'] == 0:
                raise ServerCLIExecObservationUnavailable(receipt)
            return {**result, 'result': {**outcome, 'exit_code': state['exit_code']}}
        if (type(outcome.get('exit_code')) is not int or outcome['exit_code'] != state['exit_code']
                or outcome['ok'] != (outcome['exit_code'] == 0 and outcome['code'] == 'ok')
                or outcome.get('remote') != remote_name or outcome.get('target') != proof.get('server_cli.exec_target')
                or outcome.get('service') != proof.get('server_cli.exec_service')
                or any(type(outcome.get(key)) is not bool for key in ('stdout_truncated', 'stderr_truncated'))):
            raise ServerCLIExecObservationUnavailable(receipt)
        if proof.get('server_cli.output_contract') == 'artifact.v1':
            from sandbox.application.server_cli_capture import read_server_cli_capture, CaptureUnavailable
            reading.step, reading.cause = 'capture', 'capture_unusable'
            try:
                decoded = read_server_cli_capture(outcome, receipt=receipt, state=state,
                    control=control if early is None else early.control)
            except CaptureUnavailable as error:
                raise ServerCLIExecObservationUnavailable(
                    receipt, cause=getattr(error, 'exec_cause', None)) from None
            return {**result, 'result': decoded}
        if ('capture' in outcome or any(not isinstance(outcome.get(key), str) for key in ('stdout', 'stderr'))):
            raise ServerCLIExecObservationUnavailable(receipt)
        return {**result, 'result': outcome}
    except ServerCLIExecObservationUnavailable as error:
        error.exec_step, error.lifecycle = reading.step, reading.lifecycle
        error.exec_cause = error.exec_cause or reading.cause
        raise
    except (ValueError, TypeError, KeyError):
        raise ServerCLIExecObservationUnavailable(receipt, step=reading.step, cause=reading.cause,
                                                  lifecycle=reading.lifecycle) from None
    except (RemoteJobTransportError, RemoteProtocolError, ServerCLIUnavailable, OSError) as error:
        raise ServerCLIExecObservationUnavailable(receipt, step=reading.step, cause=failure_cause(error),
                                                  lifecycle=reading.lifecycle) from None
