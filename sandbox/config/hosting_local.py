"""Owner-machine policy for explicitly selected local hosting endpoints."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import ipaddress
import json
from pathlib import PurePosixPath
from typing import Mapping


class LocalHostingConfigError(ValueError):
    code = "host_local_policy_invalid"


@dataclass(frozen=True)
class LocalHostingPolicy:
    front_door: str
    origin_ipv4: str
    engine_socket: str
    origin_ipv6: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.front_door, str) or self.front_door not in {"caddy", "nginx"}:
            raise LocalHostingConfigError("local hosting requires an explicit caddy or nginx front door")
        if (not isinstance(self.engine_socket, str) or not self.engine_socket.startswith("/")
                or self.engine_socket == "/" or "\x00" in self.engine_socket
                or ".." in PurePosixPath(self.engine_socket).parts
                or str(PurePosixPath(self.engine_socket)) != self.engine_socket):
            raise LocalHostingConfigError("local hosting requires an explicit absolute Unix engine socket")
        try:
            if (not isinstance(self.origin_ipv4, str)
                    or str(ipaddress.IPv4Address(self.origin_ipv4)) != self.origin_ipv4):
                raise ValueError
            if (self.origin_ipv6 is not None and
                    (not isinstance(self.origin_ipv6, str)
                     or str(ipaddress.IPv6Address(self.origin_ipv6)) != self.origin_ipv6)):
                raise ValueError
        except (ValueError, TypeError):
            raise LocalHostingConfigError("local hosting origin addresses must be canonical IP literals") from None

    def as_mapping(self) -> dict:
        return {"version": 1, "front_door": self.front_door,
                "origin_ipv4": self.origin_ipv4, "origin_ipv6": self.origin_ipv6,
                "engine_socket": self.engine_socket}

    @property
    def digest(self) -> str:
        encoded = json.dumps(self.as_mapping(), sort_keys=True, separators=(",", ":")).encode()
        return "sha256:" + hashlib.sha256(encoded).hexdigest()


def machine_local_hosting_provider(machine: Mapping) -> LocalHostingPolicy | None:
    """Absent is inert. Only the owner-machine channel can supply this policy."""
    if not isinstance(machine, Mapping):
        raise LocalHostingConfigError("machine configuration must be an object")
    if "hosting" not in machine:
        return None
    hosting = machine["hosting"]
    if not isinstance(hosting, Mapping):
        raise LocalHostingConfigError("machine hosting configuration must be an object")
    if "local" not in hosting:
        return None
    raw = hosting["local"]
    required = {"version", "front_door", "origin_ipv4", "engine_socket"}
    if (type(raw) is not dict or not required <= set(raw)
            or not set(raw) <= required | {"origin_ipv6"}
            or type(raw["version"]) is not int or raw["version"] != 1):
        raise LocalHostingConfigError("invalid hosting.local version or fields")
    return LocalHostingPolicy(raw["front_door"], raw["origin_ipv4"], raw["engine_socket"],
                              raw.get("origin_ipv6"))
