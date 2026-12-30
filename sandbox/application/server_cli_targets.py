"""Installed owner target metadata. These dictionaries never authorize execution."""
from __future__ import annotations

import re
import time

from sandbox.application.server_cli import ADMISSION_VERB, ServerCLIUnavailable
from sandbox.application.server_cli_exec_cause import at_step, tagged

CONTRACT = 'host.target-inspect.v1'
# Typed selector refusals the installed inspector reports. Any other failure
# stays the generic unavailable error.
TARGET_REFUSAL_CODES = frozenset({
    'host_server_target_evidence_unavailable', 'host_target_busy', 'host_target_invalid',
    'host_target_unverified'})


class ServerTargetRefused(ServerCLIUnavailable):
    """The server refused the selector with one known code; nothing was accepted."""

    def __init__(self, code, *, reason=None, locator=None):
        super().__init__('installed owner target observation was refused')
        self.code = code
        # Optional closed sub-cause (protocol 29); ``code`` never changes.
        self.reason, self.locator = None, None
        from sandbox.application.server_cli_exec import TARGET_REASON_CODES, target_reason
        if code in TARGET_REASON_CODES:
            self.reason, self.locator = target_reason(reason, locator)


def installed_inspector():
    try:
        from sandbox.hosting.server_target_selection import inspect_server_exec_target
    except ImportError:
        raise ServerCLIUnavailable('installed owner target inspector is not assembled') from None
    if not callable(inspect_server_exec_target):
        raise ServerCLIUnavailable('installed owner target inspector is not assembled')
    return inspect_server_exec_target


def _text(value, limit=4096):
    return isinstance(value, str) and 0 < len(value) <= limit and not any(ord(ch) < 32 for ch in value)


def validate_selector_request(origin_remote_name, *, target=None, name=None, environment=None):
    if (not isinstance(origin_remote_name, str)
            or re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,63}', origin_remote_name) is None
            or bool(target) == bool(name)
            or (target is not None and not _text(target, 256))
            or (name is not None and (not isinstance(name, str) or re.fullmatch(r'[a-z0-9][a-z0-9-]{0,62}', name) is None))
            or (environment is not None and not _text(environment, 128))):
        raise ServerCLIUnavailable('target selector is invalid')


def validate_target_snapshot(value, *, owner, origin_remote_name):
    from sandbox.jobs.server_cli_retained import target_snapshot
    try:
        target_snapshot(value)
    except (ValueError, TypeError):
        raise ServerCLIUnavailable('owner target metadata schema is invalid') from None
    if (value.get('origin_remote_name') != origin_remote_name
            or any(value.get(field) != getattr(owner, field) for field in
                   ('target_identity', 'ownership_marker', 'runtime_revision'))):
        raise ServerCLIUnavailable('owner target metadata identity changed or is unavailable')
    return value


def inspect_current_server_target(*, origin_remote_name, target=None, name=None, environment=None):
    from sandbox.application.server_cli import read_current_server_owner
    validate_selector_request(origin_remote_name, target=target, name=name, environment=environment)
    owner = read_current_server_owner()
    value = installed_inspector()(origin_remote_name=origin_remote_name,
        target=target, name=name, environment=environment)
    if read_current_server_owner() != owner:
        raise ServerCLIUnavailable('installed receiver changed during target observation')
    return {'ok': True, **validate_target_snapshot(value, owner=owner, origin_remote_name=origin_remote_name)}


def observe_server_cli_target(remote_name, *, target=None, name=None, environment=None, budget_seconds=45,
                              registration=None):
    """No local checkout, staging, secret preflight, job or execution grant.

    ``registration`` (optional) is the alias's record this command started with.
    The answer then holds for that record, or the observation is refused.
    """
    import math
    from types import SimpleNamespace
    from sandbox.application.server_cli_registration import same_registration
    from sandbox.application.server_cli_result_wait import read_beside
    from sandbox.core import _remote
    from sandbox.resources.context import authenticated_target_identity
    from sandbox.transports.remote_jobs import RemoteJobTransport
    try:
        validate_selector_request(remote_name, target=target, name=name, environment=environment)
    except ServerCLIUnavailable:
        validate_selector_request(remote_name, name='valid')  # A bad alias is not a bad selector.
        raise ServerTargetRefused('host_target_invalid') from None
    if (isinstance(budget_seconds, bool) or not isinstance(budget_seconds, (int, float))
            or not math.isfinite(budget_seconds) or not 0 < budget_seconds <= 300):
        raise ServerCLIUnavailable('owner target observation budget is invalid')
    deadline = time.monotonic() + budget_seconds
    def remaining():
        left = deadline - time.monotonic()
        if left <= 0:
            raise tagged(ServerCLIUnavailable('owner target observation budget expired'),
                         'remote_budget_exhausted')
        return left
    argv = ['job-capabilities', '--inspect-host-target', '--origin-remote-name', remote_name,
            '--target' if target else '--name', target or name]
    if environment is not None:
        argv.extend(['--environment', environment])
    selected = (_remote.get_remote(remote_name, budget_seconds=remaining())
                if registration is None else registration)
    if (not isinstance(selected, dict) or selected.get('joined') is not True
            or selected.get('control_transport') != 'tailscale'):
        raise ServerCLIUnavailable('joined owner target identity is unavailable')
    transport = RemoteJobTransport(deploy=None, ssh_run=_remote.ssh_run,
        remote_lookup=lambda name: selected if name == remote_name else None,
        remote_sb_path=_remote.remote_sb_path)
    # Metadata only, so it may run beside the identity read. Its answer counts
    # only after that identity is proven, and only if it names the same one.
    inspected = read_beside(lambda: transport.control(remote_name, argv, timeout=remaining()))
    with at_step('identity'):
        identity = authenticated_target_identity(remote_name, budget_seconds=remaining(),
                                                 verb=ADMISSION_VERB)
    record = _remote.get_remote(remote_name, budget_seconds=remaining())
    if (not isinstance(record, dict) or record.get('joined') is not True
            or record.get('control_transport') != 'tailscale'
            or (record.get('control_identity') or {}).get('target_identity') != identity['target_identity']
            or not same_registration(selected, record)):
        raise tagged(ServerCLIUnavailable('joined owner target identity is unavailable'),
                     'registration_changed')
    service = record.get('mcp_service') or {}
    expected = SimpleNamespace(target_identity=identity['target_identity'],
        ownership_marker=service.get('ownership_marker'), runtime_revision=service.get('runtime_revision'))
    from sandbox.transports.remote_jobs import RemoteJobTransportError
    try:
        result = inspected()
    except RemoteJobTransportError as error:
        if error.remote_code in TARGET_REFUSAL_CODES:
            raise ServerTargetRefused(error.remote_code, reason=getattr(error, 'remote_reason', None),
                                      locator=getattr(error, 'remote_locator', None)) from None
        raise
    if not isinstance(result, dict) or result.get('ok') is not True:
        raise ServerCLIUnavailable('installed owner target observation is unavailable')
    snapshot = {key: value for key, value in result.items() if key != 'ok'}
    if service.get('runtime_revision') != snapshot.get('runtime_revision'):
        raise tagged(ServerCLIUnavailable('installed owner runtime is not the registered one'),
                     'runtime_changed')
    validate_target_snapshot(snapshot, owner=expected, origin_remote_name=remote_name)
    if ((name is not None and snapshot['name'] != name)
            or (environment is not None and snapshot['environment'] != environment)
            or (target is not None and target != snapshot['project'] + '/' + snapshot['environment'])):
        raise ServerCLIUnavailable('installed owner target selector changed')
    remaining()
    return snapshot
