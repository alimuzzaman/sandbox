"""Endpoint selection and identity, independent of transport and credentials."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
from typing import Literal, TypeAlias

from sandbox.config.hosting_local import LocalHostingPolicy


class EndpointRefusal(ValueError):
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


def _remote_name(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", value):
        raise EndpointRefusal("host_endpoint_invalid", "a registered remote name is required")
    return value


@dataclass(frozen=True)
class RegisteredRemote:
    name: str

    def __post_init__(self) -> None:
        _remote_name(self.name)

    @property
    def kind(self) -> Literal["remote"]:
        return "remote"

    def public(self) -> dict:
        return {"kind": self.kind, "id": self.name}


@dataclass(frozen=True)
class OwnerLocal:
    """A context produced by the owner-local provider, never caller path input."""

    machine_identity: str
    uid: int
    home: Path
    revision: str
    policy: LocalHostingPolicy

    def __post_init__(self) -> None:
        if (not isinstance(self.machine_identity, str)
                or not re.fullmatch(r"[0-9a-f]{24}", self.machine_identity)
                or type(self.uid) is not int or self.uid < 0
                or not isinstance(self.home, Path) or not self.home.is_absolute()
                or self.home == Path("/")
                or any(part in {".", ".."} for part in self.home.parts)
                or "\x00" in str(self.home)
                or not isinstance(self.revision, str)
                or not re.fullmatch(r"[0-9a-f]{24}", self.revision)
                or type(self.policy) is not LocalHostingPolicy):
            raise EndpointRefusal("host_endpoint_invalid", "invalid owner-local endpoint identity")

    @property
    def kind(self) -> Literal["local"]:
        return "local"

    @property
    def identity(self) -> str:
        binding = json.dumps(
            [self.machine_identity, self.uid, str(self.home)], separators=(",", ":"))
        return "local-" + hashlib.sha256(binding.encode()).hexdigest()[:24]

    def public(self) -> dict:
        return {"kind": self.kind, "id": self.identity}

    @property
    def authority_digest(self) -> str:
        binding = {"kind": self.kind, "machine_identity": self.machine_identity,
                   "uid": self.uid, "home": str(self.home), "policy": self.policy.as_mapping()}
        encoded = json.dumps(binding, sort_keys=True, separators=(",", ":")).encode()
        return "sha256:" + hashlib.sha256(encoded).hexdigest()


Endpoint: TypeAlias = RegisteredRemote | OwnerLocal


@dataclass(frozen=True)
class Selection:
    """Unresolved CLI/IPC choice. A local choice carries no uid or path."""

    endpoint: Literal["local", "remote"]
    remote: str | None = None

    def __post_init__(self) -> None:
        if self.endpoint == "local":
            if self.remote is not None:
                raise EndpointRefusal("host_endpoint_invalid", "--here cannot be combined with --remote")
        elif self.endpoint == "remote":
            _remote_name(self.remote)
        else:
            raise EndpointRefusal("host_endpoint_invalid", "unknown hosted endpoint selection")

    @classmethod
    def from_options(cls, *, here: object = False, remote: object = None) -> Selection:
        if type(here) is not bool or (remote is not None and not isinstance(remote, str)):
            raise EndpointRefusal("host_endpoint_invalid", "invalid hosted endpoint options")
        if here:
            return cls("local", remote)
        if remote is None:
            raise EndpointRefusal("host_endpoint_invalid", "select exactly one of --here or --remote")
        return cls("remote", remote)

    @classmethod
    def from_mapping(cls, value: object) -> Selection:
        if type(value) is not dict or set(value) != {"kind", "remote"}:
            raise EndpointRefusal("host_endpoint_invalid", "invalid serialized endpoint selection")
        return cls(value["kind"], value["remote"])

    def as_mapping(self) -> dict:
        return {"kind": self.endpoint, "remote": self.remote}
