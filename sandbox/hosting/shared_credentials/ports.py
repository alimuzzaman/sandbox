"""Narrow fail-closed protocol seams to sibling installation and owner-runtime stacks.

Stack 2 (this package) does not own ``sandbox.installation.*``,
``sandbox.hosting.baselines.*``, ``sandbox.hosting.owner_*``, or
``sandbox.hosting.endpoints.*``. Every cross-stack dependency passes through
this module via lazy concrete imports that fail closed when the sibling stack
is not yet installed. No wire-selectable callback or test stub registry exists;
Phase 2 wiring only needs the sibling modules present (or a 1-line path update
in the corresponding loader here).
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Protocol, runtime_checkable


class SiblingPortUnavailableError(ImportError):
    """Raised when a required sibling-stack adapter module is not installed."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


@runtime_checkable
class InstallationBindingPort(Protocol):
    """Stack 1 seam: read and validate installation-owned binding state."""

    def read_installation_binding(self, *, home: Path | str) -> Mapping[str, Any]: ...
    def validate_current(self, binding: Mapping[str, Any], *, home: Path | str) -> None: ...


@runtime_checkable
class HeldWriterPort(Protocol):
    """Stack 3 seam: validate canonical held host-writer proof."""

    HeldWriterBinding: type

    def require_held_writer(self, proof: object, *, expected: object) -> None: ...


@runtime_checkable
class OwnerPeerAdmissionPort(Protocol):
    """Stack 3 seam: concrete kernel-authenticated owner peer types."""

    OriginalPeerAdmission: type
    AuthenticatedOwnerPeer: type


@runtime_checkable
class OwnerTargetPort(Protocol):
    """Stack 3 seam: read and revalidate registered owner hosting targets."""

    def read_registered_owner_target(self, *, name: str) -> Any: ...
    def require_current(self, hosted: object) -> Any: ...


@runtime_checkable
class OwnerEndpointPort(Protocol):
    """Stack 3 seam: local owner identity, canonical target key, and repository."""

    CanonicalTarget: type

    def owner_local(self) -> Any: ...
    def require_current(self, owner: object, *, engine: bool = False) -> None: ...
    def owner_repository(self, owner: object) -> Any: ...
    def owner_state_key(self, project: str, environment: str) -> str: ...


@dataclass(frozen=True, slots=True)
class _InstallationBindingAdapter:
    _read: Any
    _validate: Any

    def read_installation_binding(self, *, home: Path | str) -> Mapping[str, Any]:
        return self._read(home=home)

    def validate_current(self, binding: Mapping[str, Any], *, home: Path | str) -> None:
        self._validate(binding, home=home)


@dataclass(frozen=True, slots=True)
class _HeldWriterAdapter:
    HeldWriterBinding: type
    _require: Any

    def require_held_writer(self, proof: object, *, expected: object) -> None:
        self._require(proof, expected=expected)


@dataclass(frozen=True, slots=True)
class _OwnerPeerAdmissionAdapter:
    OriginalPeerAdmission: type
    AuthenticatedOwnerPeer: type


@dataclass(frozen=True, slots=True)
class _OwnerTargetAdapter:
    _read: Any
    _require_current: Any

    def read_registered_owner_target(self, *, name: str) -> Any:
        return self._read(name=name)

    def require_current(self, hosted: object) -> Any:
        return self._require_current(hosted)


@dataclass(frozen=True, slots=True)
class _OwnerEndpointAdapter:
    CanonicalTarget: type
    _owner_local: Any
    _require_current: Any
    _owner_repository: Any
    _owner_state_key: Any

    def owner_local(self) -> Any:
        return self._owner_local()

    def require_current(self, owner: object, *, engine: bool = False) -> None:
        if engine:
            self._require_current(owner, engine=True)
        else:
            self._require_current(owner)

    def owner_repository(self, owner: object) -> Any:
        return self._owner_repository(owner)

    def owner_state_key(self, project: str, environment: str) -> str:
        return self._owner_state_key(project, environment)


def load_installation_binding_port() -> InstallationBindingPort:
    """Resolve the Stack 1 installation-binding module lazily and fail closed."""
    try:
        from sandbox.installation.binding import read_installation_binding, validate_current
    except ImportError:
        raise SiblingPortUnavailableError("credential_installation_adapter_unavailable") from None
    return _InstallationBindingAdapter(read_installation_binding, validate_current)


def load_held_writer_port() -> HeldWriterPort:
    """Resolve the Stack 3 canonical held-writer module lazily and fail closed."""
    try:
        from sandbox.hosting.canonical_held_writer import HeldWriterBinding, require_held_writer
    except ImportError:
        try:
            from sandbox.hosting.baselines.held_writer import HeldWriterBinding, require_held_writer
        except ImportError:
            raise SiblingPortUnavailableError("credential_held_writer_adapter_unavailable") from None
    return _HeldWriterAdapter(HeldWriterBinding, require_held_writer)


def load_owner_peer_admission_port() -> OwnerPeerAdmissionPort:
    """Resolve the Stack 3 kernel-authenticated owner-peer modules lazily."""
    try:
        from sandbox.hosting.owner_job_admission import OriginalPeerAdmission
        from sandbox.hosting.owner_peers import AuthenticatedOwnerPeer
    except ImportError:
        raise SiblingPortUnavailableError("owner_peer_admission_unavailable") from None
    return _OwnerPeerAdmissionAdapter(OriginalPeerAdmission, AuthenticatedOwnerPeer)


def load_owner_target_port() -> OwnerTargetPort:
    """Resolve the Stack 3 registered owner-target module lazily."""
    try:
        from sandbox.hosting.owner_targets import read_registered_owner_target, require_current
    except ImportError:
        raise SiblingPortUnavailableError("credential_owner_target_adapter_unavailable") from None
    return _OwnerTargetAdapter(read_registered_owner_target, require_current)


def load_owner_endpoint_port() -> OwnerEndpointPort:
    """Resolve the Stack 3 owner-endpoint modules lazily."""
    try:
        from sandbox.hosting.endpoints.authority import CanonicalTarget
        from sandbox.hosting.endpoints.local import owner_local, require_current
        from sandbox.hosting.endpoints.repository import owner_repository, owner_state_key
    except ImportError:
        raise SiblingPortUnavailableError("credential_owner_endpoint_adapter_unavailable") from None
    return _OwnerEndpointAdapter(
        CanonicalTarget, owner_local, require_current, owner_repository, owner_state_key,
    )


__all__ = [
    "SiblingPortUnavailableError",
    "InstallationBindingPort",
    "HeldWriterPort",
    "OwnerPeerAdmissionPort",
    "OwnerTargetPort",
    "OwnerEndpointPort",
    "load_installation_binding_port",
    "load_held_writer_port",
    "load_owner_peer_admission_port",
    "load_owner_target_port",
    "load_owner_endpoint_port",
]
