"""Kernel-authenticated owner peers shared by generic and WP supervisors."""
from __future__ import annotations

from dataclasses import dataclass, field
import socket
import struct

from sandbox.hosting.endpoints.models import EndpointRefusal
from sandbox.hosting.owner_authority import OwnerListenerAuthority
from sandbox.hosting.owner_targets import RegisteredOwnerTarget

_KEY = object()


def _refuse():
    raise EndpointRefusal('host_original_peer_unavailable', 'authenticated owner peer is unavailable')


def _peer_credentials(connection):
    if type(connection) is not socket.socket or connection.family != socket.AF_UNIX or not hasattr(socket, 'SO_PEERCRED'):
        _refuse()
    try:
        observed = struct.unpack('3i', connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
    except (OSError, struct.error):
        _refuse()
    if observed[0] <= 0 or observed[1] < 0 or observed[2] < 0:
        _refuse()
    return observed


def _peer_uid(connection):
    return _peer_credentials(connection)[1]


def _scope(scope, *, effects=False):
    if type(scope) is OwnerListenerAuthority:
        scope.require_current(effects=effects)
        return scope.authority.owner, scope.target
    # Compatibility WP scope; generic handling never invokes its worker/guard.
    from sandbox.hosting.baselines.listeners import GateListenerDescriptors
    if type(scope) is GateListenerDescriptors:
        scope.require(effects=effects)
        return scope.release._owner, scope._target
    _refuse()


@dataclass(frozen=True, repr=False)
class AuthenticatedOwnerPeer:
    _scope: object
    _connection: socket.socket
    _credentials: tuple[int, int, int]
    _key: object = field(repr=False)

    def __post_init__(self):
        if self._key is not _KEY:
            _refuse()

    def require_current(self):
        if self._key is not _KEY:
            _refuse()
        owner, _target = _scope(self._scope, effects=True)
        if _peer_credentials(self._connection) != self._credentials or self._credentials[1] != owner.uid:
            _refuse()

    @property
    def installation_binding(self):
        self.require_current()
        if type(self._scope) is OwnerListenerAuthority:
            return self._scope.authority.require_current(effects=True)
        import json
        self._scope.release.require(effects=True)
        return json.loads(self._scope.release._binding_bytes)

    @property
    def pid(self):
        self.require_current()
        return self._credentials[0]

    @property
    def owner(self):
        self.require_current()
        return _scope(self._scope)[0]

    def require_target(self, target):
        self.require_current()
        _owner, expected = _scope(self._scope)
        from .owner_plans import PlannedOwnerTarget, PreparedOwnerTarget
        if type(expected) is PlannedOwnerTarget:
            actual = target.plan if type(target) is PreparedOwnerTarget else target
            if type(actual) is not PlannedOwnerTarget or actual != expected:
                _refuse()
            actual.require_current()
        elif type(expected) is RegisteredOwnerTarget:
            if type(target) is not RegisteredOwnerTarget or target != expected:
                _refuse()
        else:
            from sandbox.hosting.baselines.targets import HostedSiteTarget
            if type(target) is not HostedSiteTarget or target.fixed_identity() != expected.fixed_identity():
                _refuse()

    def __reduce__(self):
        raise TypeError('authenticated owner peers cannot cross process boundaries')


def authenticate_owner_peer(scope, connection):
    """Actual held listener and actual accepted socket, never wire credentials."""
    owner, _target = _scope(scope)
    observed = _peer_credentials(connection)
    if observed[1] != owner.uid:
        _refuse()
    return AuthenticatedOwnerPeer(scope, connection, observed, _KEY)
