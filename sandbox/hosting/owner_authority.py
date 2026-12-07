"""Runtime-neutral installed owner authority and actual listener handoff.

No WordPress declaration, image or archive worker is required. Binding reads
create nothing and do not advertise a capability. Execution separately requires
the actual installed owner-writer handler verifier to register its capability.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
import socket
import stat

from sandbox.hosting.endpoints.local import owner_local, require_current as require_owner
from sandbox.hosting.endpoints.models import EndpointRefusal
from sandbox.hosting.owner_targets import RegisteredOwnerTarget, require_current as require_target

_KEY = object()
OWNER_WRITER_CAPABILITY = 'hosted_owner_writer_v1'


def _refuse(code='host_owner_authority_unavailable'):
    raise EndpointRefusal(code, 'installed owner authority is unavailable')


@dataclass(frozen=True, repr=False)
class InstalledOwnerAuthority:
    _owner: object
    _binding: bytes = field(repr=False)
    _key: object = field(repr=False)

    def __post_init__(self):
        if self._key is not _KEY:
            _refuse()

    @property
    def owner(self):
        return self._owner

    @property
    def binding(self):
        return json.loads(self._binding)

    def require_current(self, *, effects=False):
        if self._key is not _KEY:
            _refuse()
        require_owner(self._owner)
        try:
            from sandbox.installation.binding import validate_current
        except ImportError:
            _refuse('host_installation_binding_unavailable')
        current = validate_current(self.binding)
        if (current != self.binding or current['machine_identity'] != self._owner.machine_identity
                or current['runtime_revision'] != self._owner.revision
                or (effects and current['execution_capabilities'].get(OWNER_WRITER_CAPABILITY) != 1)):
            _refuse()
        return current

    def __reduce__(self):
        raise TypeError('installed owner authority cannot cross process boundaries')


def read_current_owner_authority() -> InstalledOwnerAuthority:
    owner = owner_local()
    try:
        from sandbox.installation.binding import read_installation_binding
    except ImportError:
        _refuse('host_installation_binding_unavailable')
    binding = read_installation_binding()
    result = InstalledOwnerAuthority(owner, json.dumps(binding, sort_keys=True,
        separators=(',', ':'), allow_nan=False).encode('utf-8'), _KEY)
    result.require_current()
    return result


def _listener_identity(listener, uid):
    if type(listener) is not socket.socket:
        _refuse('host_owner_listener_unavailable')
    try:
        observed = os.fstat(listener.fileno())
        if (listener.family != socket.AF_UNIX or listener.type != socket.SOCK_STREAM
                or not stat.S_ISSOCK(observed.st_mode) or observed.st_uid not in {0, uid}
                or listener.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN) != 1):
            _refuse('host_owner_listener_unavailable')
        return observed.st_dev, observed.st_ino
    except OSError:
        _refuse('host_owner_listener_unavailable')


@dataclass(frozen=True, repr=False)
class OwnerListenerAuthority:
    authority: InstalledOwnerAuthority
    target: object
    _listener: socket.socket
    _identity: tuple[int, int]
    _key: object = field(repr=False)

    def __post_init__(self):
        if self._key is not _KEY:
            _refuse()

    @classmethod
    def from_supervisor(cls, authority, target, listener):
        from .owner_plans import PlannedOwnerTarget
        if type(authority) is not InstalledOwnerAuthority or type(target) not in {RegisteredOwnerTarget, PlannedOwnerTarget}:
            _refuse()
        authority.require_current()
        if type(target) is PlannedOwnerTarget:
            target.require_current()
        else:
            require_target(target)
        if authority.owner != target.owner:
            _refuse()
        identity = _listener_identity(listener, target.owner.uid)
        duplicate = listener.dup()
        result = cls(authority, target, duplicate, identity, _KEY)
        try:
            result.require_current()
            return result
        except BaseException:
            duplicate.close()
            raise

    def require_current(self, *, effects=False):
        if self._key is not _KEY:
            _refuse()
        self.authority.require_current(effects=effects)
        from .owner_plans import PlannedOwnerTarget
        if type(self.target) is PlannedOwnerTarget:
            self.target.require_current()
        else:
            require_target(self.target)
        if _listener_identity(self._listener, self.target.owner.uid) != self._identity:
            _refuse('host_owner_listener_unavailable')

    def close(self):
        self._listener.close()

    def __reduce__(self):
        raise TypeError('owner listener authority is supervisor-local')
