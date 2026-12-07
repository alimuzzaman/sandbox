"""Canonical target ownership shared by local and remote endpoint adapters."""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
from pathlib import Path
import re
import secrets
from typing import Callable

from sandbox.hosting import target_lease
from sandbox.hosting.names import TARGET_PART_RE

from .local import require_current
from .models import EndpointRefusal, OwnerLocal


@dataclass(frozen=True)
class CanonicalTarget:
    machine_identity: str
    uid: int
    home: Path
    project: str
    environment: str

    def __post_init__(self) -> None:
        if (not isinstance(self.machine_identity, str)
                or not re.fullmatch(r"[0-9a-f]{24}", self.machine_identity)
                or type(self.uid) is not int or self.uid < 0
                or not isinstance(self.home, Path) or not self.home.is_absolute()
                or self.home == Path("/") or ".." in self.home.parts
                or "\x00" in str(self.home)
                or not isinstance(self.project, str) or not TARGET_PART_RE.fullmatch(self.project)
                or not isinstance(self.environment, str) or not TARGET_PART_RE.fullmatch(self.environment)):
            raise EndpointRefusal("host_target_invalid", "invalid canonical host target")

    @classmethod
    def for_owner(cls, owner: OwnerLocal, project: str, environment: str) -> CanonicalTarget:
        return cls(owner.machine_identity, owner.uid, owner.home, project, environment)

    @property
    def key(self) -> str:
        # No controller remote alias participates in host-authoritative identity.
        value = [self.machine_identity, self.uid, str(self.home), self.project, self.environment]
        return hashlib.sha256(json.dumps(value, separators=(",", ":")).encode()).hexdigest()

    @property
    def lease_path(self) -> str:
        return target_lease.lease_path(str(self.home), self.project, self.environment)


@dataclass
class TargetOwnership:
    """Held lease plus a live host fence assertion, not an expiring observation.

    This object deliberately has no automatic release on context exit. The
    owning operation must establish safe completion through its authority
    service. Losing a controller cannot silently release unknown effects.
    """

    target: CanonicalTarget
    request_id: str
    _run: Callable = field(repr=False)
    _assert_fence: Callable = field(repr=False)
    _lease: dict = field(repr=False)

    @classmethod
    def acquire(cls, target: CanonicalTarget, request_id: str, *, run: Callable,
                assert_fence: Callable) -> TargetOwnership:
        if (not isinstance(request_id, str)
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,63}", request_id)):
            raise EndpointRefusal("host_target_invalid", "invalid target operation identity")
        assert_fence(target, request_id)
        # A fresh operation owner prevents the legacy same-controller takeover
        # rule from taking a still-running operation's lease.
        lease = target_lease.acquire(run, target.lease_path, secrets.token_hex(16))
        try:
            assert_fence(target, request_id)
        except BaseException:
            # Admission failed before this object could authorize effects.
            target_lease.release(run, lease)
            raise
        return cls(target, request_id, run, assert_fence, lease)

    def _require_lease(self) -> None:
        result = self._run(target_lease.command(
            self._lease["path"], self._lease["token"], self._lease["owner"], "check"))
        if result.returncode != 0:
            raise EndpointRefusal("host_target_busy", "canonical target ownership is no longer proven")

    def require(self) -> None:
        self._require_lease()
        self._assert_fence(self.target, self.request_id)

    def _retire_completed_lease(self) -> None:
        """The completed-factory observer calls this after all effects ceased.

        This method is not effect admission and never runs from a finally block.
        The fixed host program must confirm retirement of this exact token.
        """
        result = self._run(target_lease.command(
            self._lease['path'], self._lease['token'], self._lease['owner'], 'retire'))
        if result.returncode != 0:
            raise EndpointRefusal('host_target_retirement_unknown', 'canonical lease retirement is unknown')

    def require_source(self, endpoint: OwnerLocal, project: str) -> None:
        if (CanonicalTarget.for_owner(endpoint, project, self.target.environment) != self.target):
            raise EndpointRefusal("host_target_invalid", "source authority belongs to another host target")
        require_current(endpoint)
        self.require()
