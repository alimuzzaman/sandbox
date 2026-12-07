"""Trusted-owner durable execution context, never a remote credential grant.

Constructed only inside the original local durable child. This does not issue
the proposed shared-server broker receipt or install a public dispatcher.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
import time

from . import BaselineError
from .models import BaselineRequest, OwnerWriterRequest
from .targets import HostedSiteTarget
from sandbox.hosting.endpoints.local import require_current
from sandbox.hosting.endpoints.models import OwnerLocal

_KEY = object()


def _refuse():
    raise BaselineError("baseline_admission_invalid", "original durable owner admission is unavailable")


@dataclass(frozen=True)
class OwnerJobOperation:
    owner: OwnerLocal
    request: BaselineRequest | OwnerWriterRequest
    job_id: str
    source_root: Path = field(repr=False)
    source_revision: str
    submission_digest: str
    _deadline: float = field(repr=False)
    _key: object = field(repr=False)
    _peer_authority: object = field(default=None, repr=False, compare=False)

    def __post_init__(self):
        if self._key is not _KEY:
            _refuse()

    @classmethod
    def from_current_job(cls, owner: OwnerLocal, request: BaselineRequest | OwnerWriterRequest,
                         target: HostedSiteTarget, *, source_root: Path):
        """source_root is owner-derived recorded source, never socket input."""
        from sandbox.delivery.admission import AdmissionError, validate_durable_context
        from sandbox.jobs.owner_evidence import read_owner_job_evidence
        require_current(owner)
        if type(request) not in {BaselineRequest, OwnerWriterRequest}:
            _refuse()
        try:
            root = Path(source_root).resolve(strict=True)
            context = validate_durable_context(root)
        except (AdmissionError, OSError, ValueError, RuntimeError):
            _refuse()
        if (context["request_id"] != request.request_id
                or context["source_commit"] != target.source_revision
                or (request.project, request.environment, request.name, request.copy_id, request.incarnation) !=
                   (target.project, target.environment, target.name, target.copy_id, target.incarnation)):
            _refuse()
        evidence = read_owner_job_evidence(owner.home / "runtime/jobs/registry.sqlite3",
                                             context["job_id"], include_deadline=True)
        job, submitted = evidence.get("job") or {}, evidence.get("submitted") or {}
        duration = job.get("deadline_seconds")
        if (evidence.get("state") != "known" or type(duration) is not int or not 1 <= duration <= 86400
                or submitted.get("deadline_seconds") != duration
                or job.get("request_id") != request.request_id
                or job.get("lifecycle") != "running" or job.get("finished_at") is not None
                or not isinstance(job.get("request_digest"), str) or not job["request_digest"]):
            _refuse()
        try:
            started = datetime.fromisoformat(job["started_at"].replace("Z", "+00:00"))
            if started.tzinfo is None:
                _refuse()
            remaining = duration - (datetime.now(timezone.utc) - started).total_seconds()
        except (ValueError, TypeError, KeyError, AttributeError):
            _refuse()
        # Convert once to monotonic time; later wall-clock changes cannot extend it.
        if not 0 < remaining <= duration:
            _refuse()
        operation = cls(owner, request, context["job_id"], root, target.source_revision,
                        job["request_digest"], time.monotonic() + remaining, _KEY)
        operation.require()
        return operation

    def require(self) -> None:
        from sandbox.delivery.admission import AdmissionError, validate_durable_context
        from sandbox.jobs.owner_evidence import read_owner_job_evidence
        if self._key is not _KEY or time.monotonic() >= self._deadline:
            _refuse()

        if self._peer_authority is not None:
            from sandbox.hosting.owner_job_admission import OriginalPeerAdmission, _PreparedPeerOperation
            peer = self._peer_authority
            if (type(peer) not in {OriginalPeerAdmission, _PreparedPeerOperation} or peer.request != self.request
                    or peer.job_id != self.job_id or peer.source_root != self.source_root
                    or peer.submission_digest != self.submission_digest
                    or peer.target.source_revision != self.source_revision
                    or peer.deadline_monotonic != self._deadline):
                _refuse()
            peer.require_current()
            return

        require_current(self.owner)
        try:
            context = validate_durable_context(self.source_root, wait_seconds=0)
        except AdmissionError:
            _refuse()
        evidence = read_owner_job_evidence(self.owner.home / "runtime/jobs/registry.sqlite3", self.job_id)
        job = evidence.get("job") or {}
        if (context["job_id"] != self.job_id or context["request_id"] != self.request.request_id
                or context["source_commit"] != self.source_revision
                or evidence.get("state") != "known" or job.get("lifecycle") != "running"
                or job.get("finished_at") is not None or job.get("request_digest") != self.submission_digest
                or time.monotonic() >= self._deadline):
            _refuse()

    @property
    def deadline_monotonic(self) -> float:
        """A bound, not a grant; execution must still revalidate require()."""
        return self._deadline

    def _require_original_observation(self):
        """Terminal cleanup observer; this never authorizes execution/consume."""
        if self._key is not _KEY or time.monotonic() >= self._deadline:
            _refuse()
        from sandbox.hosting.owner_job_admission import _PreparedPeerOperation
        if type(self._peer_authority) is _PreparedPeerOperation:
            peer = self._peer_authority
            if (peer.request != self.request or peer.job_id != self.job_id
                    or peer.source_root != self.source_root or peer.submission_digest != self.submission_digest
                    or peer.deadline_monotonic != self._deadline
                    or peer.target.source_revision != self.source_revision):
                _refuse()
            peer.require_original()
        else:
            self.require()
        if time.monotonic() >= self._deadline:
            _refuse()

    @classmethod
    def from_authenticated_peer(cls, peer, request, target, *, job_id, expected_argv):
        """Persistent supervisor admission from kernel peer + retained original.

        This does not accept a serialized OwnerJobOperation or context frame.
        """
        from sandbox.hosting.owner_job_admission import OriginalPeerAdmission
        from sandbox.hosting.owner_job_admission import require_original_peer_admission
        admitted = OriginalPeerAdmission.from_authenticated_peer(peer, request, target,
            job_id=job_id, expected_argv=expected_argv)
        return require_original_peer_admission(admitted)
