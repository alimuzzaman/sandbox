"""Verify an installed worker release through genuine owner lifecycle ports.

The binding and root-controlled extension ports are injected by installed
composition. Public input never supplies a port, binding, descriptor or image.
No provider is imported or defaulted here while 089 implementation is pending.
Verification alone does not install a handler, listener or execution capability.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import re
from typing import Mapping, Protocol

from . import BaselineError
from sandbox.hosting.endpoints.models import OwnerLocal
from sandbox.hosting.endpoints.local import require_current

WORKER_EXTENSION = "hosting.baseline.worker.v1"
WORKER_CAPABILITY = "hosted_baseline_worker_v1"
_VERIFIED = object()


class InstallationPort(Protocol):
    """Server-only adapter to genuine lifecycle-initialized 089 authority.

    read_binding/validate_current wrap the accepted binding APIs when actually
    implemented; read_extension is a root-controlled release registration port.
    These are in-process dependency contracts, not public request methods.
    """
    def read_binding(self) -> Mapping: ...
    def validate_current(self, binding: Mapping) -> Mapping: ...
    def read_extension(self, name: str, binding: Mapping) -> Mapping: ...


def _refuse():
    raise BaselineError("baseline_worker_unavailable", "installed baseline worker authority is unavailable")


def _hex(value, length):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{" + str(length) + "}", value) is not None


def _binding(value, owner):
    fields = {"schema_version", "installation_id", "incarnation", "machine_identity", "ownership_marker",
              "runtime_revision", "policy_revision", "policy_digest", "execution_capabilities", "layout_kind"}
    if (type(value) is not dict or set(value) != fields
            or type(value["schema_version"]) is not int or value["schema_version"] != 1
            or any(not _hex(value[key], 32) for key in ("installation_id", "incarnation"))
            or any(not _hex(value[key], 24) for key in ("machine_identity", "ownership_marker", "runtime_revision"))
            or not _hex(value["policy_digest"], 64)
            or value["machine_identity"] != owner.machine_identity or value["runtime_revision"] != owner.revision
            or not isinstance(value["policy_revision"], str)
            or not 1 <= len(value["policy_revision"].encode("utf-8")) <= 256
            or any(ord(char) < 32 or ord(char) == 127 for char in value["policy_revision"])
            or value["layout_kind"] not in {"owner", "managed"}
            or type(value["execution_capabilities"]) is not dict or len(value["execution_capabilities"]) > 128):
        _refuse()
    for key, version in value["execution_capabilities"].items():
        if (not isinstance(key, str) or not re.fullmatch(r"[a-z][a-z0-9_.-]{0,127}", key)
                or type(version) is not int or not 0 <= version <= 2147483647):
            _refuse()
    # Detached immutable bytes: later mutation of provider-owned mappings cannot
    # change the authority this object was constructed to revalidate.
    return json.loads(json.dumps(value, sort_keys=True, separators=(",", ":")))


@dataclass(frozen=True)
class WorkerDescriptor:
    installation_id: str
    incarnation: str
    runtime_revision: str
    policy_digest: str
    image_id: str
    source_digest: str
    platform: str = "linux/amd64"
    protocol: int = 1

    def __post_init__(self):
        if (not _hex(self.installation_id, 32) or not _hex(self.incarnation, 32)
                or not _hex(self.runtime_revision, 24) or not _hex(self.policy_digest, 64)
                or not isinstance(self.image_id, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", self.image_id)
                or not _hex(self.source_digest, 64) or self.platform != "linux/amd64"
                or type(self.protocol) is not int or self.protocol != 1):
            _refuse()

    def as_mapping(self):
        return {"schema_version": 1, **{key: getattr(self, key) for key in self.__dataclass_fields__}}

    @property
    def digest(self):
        return hashlib.sha256(json.dumps(self.as_mapping(), sort_keys=True,
                                        separators=(",", ":")).encode()).hexdigest()

    @classmethod
    def parse(cls, value):
        if (type(value) is not dict or set(value) != {"schema_version", *cls.__dataclass_fields__}
                or type(value["schema_version"]) is not int or value["schema_version"] != 1):
            _refuse()
        return cls(**{key: value[key] for key in cls.__dataclass_fields__})


@dataclass(frozen=True)
class VerifiedWorkerRelease:
    descriptor: WorkerDescriptor
    _port: InstallationPort = field(repr=False)
    _owner: OwnerLocal = field(repr=False)
    _binding_bytes: bytes = field(repr=False)
    _key: object = field(repr=False)

    def __post_init__(self):
        if self._key is not _VERIFIED:
            _refuse()

    @classmethod
    def from_installed_port(cls, port: InstallationPort, owner: OwnerLocal, engine,
                            *, expected_source_digest: str):
        """expected_source_digest comes from the fixed Sandbox worker bundle."""
        require_current(owner)
        if not _hex(expected_source_digest, 64):
            _refuse()
        try:
            binding = _binding(dict(port.read_binding()), owner)
            if _binding(dict(port.validate_current(binding)), owner) != binding:
                _refuse()
            extension = port.read_extension(WORKER_EXTENSION, binding)
            if type(extension) is not dict or set(extension) != {"digest", "descriptor"}:
                _refuse()
            descriptor = WorkerDescriptor.parse(extension["descriptor"])
            if (extension["digest"] != descriptor.digest or descriptor.source_digest != expected_source_digest
                    or (descriptor.installation_id, descriptor.incarnation, descriptor.runtime_revision,
                        descriptor.policy_digest) != (binding["installation_id"], binding["incarnation"],
                                                      binding["runtime_revision"], binding["policy_digest"])):
                _refuse()
            image = engine.worker_image(descriptor.image_id)
            if (image != {"image_id": descriptor.image_id, "source_digest": descriptor.source_digest,
                          "platform": descriptor.platform, "protocol": descriptor.protocol}):
                _refuse()
            data = json.dumps(binding, sort_keys=True, separators=(",", ":")).encode()
            result = cls(descriptor, port, owner, data, _VERIFIED)
            result.require()
            return result
        except Exception:
            _refuse()

    def require(self, *, effects: bool = False):
        require_current(self._owner)
        if self._key is not _VERIFIED:
            _refuse()
        try:
            binding = json.loads(self._binding_bytes)
            current = _binding(dict(self._port.validate_current(binding)), self._owner)
            if current != binding:
                _refuse()
            extension = self._port.read_extension(WORKER_EXTENSION, current)
            if (type(extension) is not dict or set(extension) != {"digest", "descriptor"}
                    or extension["digest"] != self.descriptor.digest
                    or extension["descriptor"] != self.descriptor.as_mapping()
                    or (effects and current["execution_capabilities"].get(WORKER_CAPABILITY) != 1)):
                _refuse()
        except Exception:
            _refuse()
