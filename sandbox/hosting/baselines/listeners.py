"""Supervisor-held listener verification, independent of filesystem discovery.

Root-controlled policy comes from a registered extension and actual AF_UNIX
listeners arrive out of band. Neither a descriptor dictionary nor a socket
pathname grants access. No socket is created or bound by reading this module.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import os
import socket
import stat

from . import BaselineError
from .release import VerifiedWorkerRelease
from .targets import HostedSiteTarget, HostedTargetRepository
from sandbox.hosting.owner_peers import AuthenticatedOwnerPeer, _peer_uid, authenticate_owner_peer

LISTENER_EXTENSION = "hosting.baseline.listeners.v1"
_KEY = object()


def _refuse():
    raise BaselineError("baseline_listener_unavailable", "protected gate listener authority is unavailable")


def _listener(value, owner_uid):
    if type(value) is not socket.socket:
        _refuse()
    try:
        observed = os.fstat(value.fileno())
        if (value.family != socket.AF_UNIX or value.type != socket.SOCK_STREAM
                or not stat.S_ISSOCK(observed.st_mode) or observed.st_uid not in {0, owner_uid}
                or value.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN) != 1):
            _refuse()
        return observed.st_dev, observed.st_ino
    except OSError:
        _refuse()


def _policy(release):
    release.require()
    try:
        binding = json.loads(release._binding_bytes)
        registered = release._port.read_extension(LISTENER_EXTENSION, binding)
        if type(registered) is not dict or set(registered) != {"digest", "descriptor"}:
            _refuse()
        value = registered["descriptor"]
        fields = {"schema_version", "installation_id", "incarnation", "runtime_revision", "policy_digest",
                  "worker_release_digest", "front_door", "ingress_uids"}
        if (type(value) is not dict or set(value) != fields or type(value["schema_version"]) is not int
                or value["schema_version"] != 1 or value["installation_id"] != binding["installation_id"]
                or value["incarnation"] != binding["incarnation"]
                or value["runtime_revision"] != binding["runtime_revision"]
                or value["policy_digest"] != binding["policy_digest"]
                or value["worker_release_digest"] != release.descriptor.digest
                or value["front_door"] != release._owner.policy.front_door
                or type(value["ingress_uids"]) is not list or not 1 <= len(value["ingress_uids"]) <= 4
                or any(type(uid) is not int or not 0 <= uid < 4294967295 for uid in value["ingress_uids"])
                or len(set(value["ingress_uids"])) != len(value["ingress_uids"])):
            _refuse()
        encoded = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
        if registered["digest"] != hashlib.sha256(encoded).hexdigest():
            _refuse()
        return encoded
    except Exception:
        _refuse()


@dataclass(frozen=True, repr=False)
class GateListenerDescriptors:
    release: VerifiedWorkerRelease
    control: socket.socket
    ingress: socket.socket
    _control_identity: tuple[int, int] = field(repr=False)
    _ingress_identity: tuple[int, int] = field(repr=False)
    _policy_bytes: bytes = field(repr=False)
    _target: HostedSiteTarget = field(repr=False)
    _key: object = field(repr=False)

    def __post_init__(self):
        if self._key is not _KEY:
            _refuse()

    @classmethod
    def from_supervisor(cls, release: VerifiedWorkerRelease, *, target: HostedSiteTarget, control, ingress):
        """Only installed supervisor composition supplies actual listener FDs."""
        if type(release) is not VerifiedWorkerRelease:
            _refuse()
        policy = _policy(release)
        if type(target) is not HostedSiteTarget:
            _refuse()
        retained = HostedTargetRepository(release._owner).require(target.project, target.environment, ready=False)
        if retained.as_mapping() != target.as_mapping() or target.state == "retired":
            _refuse()
        uid = release._owner.uid
        control_id, ingress_id = _listener(control, uid), _listener(ingress, uid)
        if control_id == ingress_id:
            _refuse()
        control_copy = control.dup()
        try:
            ingress_copy = ingress.dup()
        except BaseException:
            control_copy.close()
            raise
        result = cls(release, control_copy, ingress_copy, control_id, ingress_id, policy, target, _KEY)
        try:
            result.require()
        except BaseException:
            result.close()
            raise
        return result

    def require(self, *, effects: bool = False):
        if self._key is not _KEY:
            _refuse()
        self.release.require(effects=effects)
        retained = HostedTargetRepository(self.release._owner).require(
            self._target.project, self._target.environment, ready=False)
        if retained.fixed_identity() != self._target.fixed_identity() or retained.state == "retired":
            _refuse()
        if (_policy(self.release) != self._policy_bytes
                or _listener(self.control, self.release._owner.uid) != self._control_identity
                or _listener(self.ingress, self.release._owner.uid) != self._ingress_identity):
            _refuse()

    def authenticate_control(self, connection: socket.socket):
        return authenticate_owner_peer(self, connection)

    def authenticate_ingress(self, connection: socket.socket):
        self.require(effects=True)
        policy = json.loads(self._policy_bytes)
        if _peer_uid(connection) not in policy["ingress_uids"]:
            _refuse()

    def close(self):
        self.control.close()
        self.ingress.close()
