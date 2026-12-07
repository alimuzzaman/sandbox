"""Original owner-child admission at a persistent supervisor, not an agent grant.

The connection's kernel identity and retained original job are independent of
request fields. Source/argv selectors alone never construct this authority.
There is no installed/public dispatcher for this loader yet.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import stat
import time

from .baselines import BaselineError
from .owner_peers import AuthenticatedOwnerPeer
from .baselines.models import BaselineRequest, OwnerWriterRequest
from .baselines.targets import HostedSiteTarget, HostedTargetRepository
from sandbox.hosting.owner_targets import RegisteredOwnerTarget, require_current as require_registered_target
from sandbox.hosting.owner_plans import PlannedOwnerTarget, OwnerPreparationRequest, PreparedOwnerTarget
from sandbox.jobs.owner_evidence import read_owner_job_evidence
from sandbox.jobs.process import capture_process_identity, is_boot_session_identity
from sandbox.hosting.endpoints.source import _git

_KEY = object()


def _refuse():
    raise BaselineError('host_original_job_unavailable', 'authenticated original owner job is unavailable')


def _kernel_remaining(process, duration):
    """Conservative original Linux child deadline, independent of wall clocks.

    The supervisor starts its timeout after the child starts. Using the child's
    boot-relative start can shorten that bound but cannot renew it on admission.
    Boot identity and the actual child start are independently rechecked below.
    """
    try:
        raw = process['child_start_identity']
        if type(raw) is not str or not raw.isascii() or not raw.isdecimal() or len(raw) > 24:
            _refuse()
        ticks = os.sysconf('SC_CLK_TCK')
        if type(ticks) is not int or ticks <= 0 or not hasattr(time, 'CLOCK_BOOTTIME'):
            _refuse()
        now = time.clock_gettime(time.CLOCK_BOOTTIME)
        remaining = int(raw) / ticks + duration - now
        if not math.isfinite(remaining) or not 0 < remaining <= duration:
            _refuse()
        return remaining
    except (OSError, KeyError, ValueError, TypeError, OverflowError):
        _refuse()


def _require_target(owner, target):
    if type(target) in {PlannedOwnerTarget, PreparedOwnerTarget}:
        if target.owner != owner:
            _refuse()
        target.require_current()
    elif type(target) is RegisteredOwnerTarget:
        if target.owner != owner:
            _refuse()
        require_registered_target(target)
    elif type(target) is HostedSiteTarget:
        if HostedTargetRepository(owner).require(target.project, target.environment, ready=False).as_mapping() != target.as_mapping():
            _refuse()
    else:
        _refuse()


def invocation_digest(argv):
    if (type(argv) is not tuple or not 1 <= len(argv) <= 256
            or any(type(value) is not str or '\x00' in value for value in argv)
            or not argv[0] or sum(len(value.encode('utf-8')) for value in argv) > 65536):
        _refuse()
    return 'sha256:' + hashlib.sha256(json.dumps(list(argv), ensure_ascii=False,
        separators=(',', ':'), allow_nan=False).encode('utf-8')).hexdigest()


@dataclass(frozen=True, repr=False)
class OriginalPeerAdmission:
    _peer: AuthenticatedOwnerPeer
    request: BaselineRequest | OwnerWriterRequest | OwnerPreparationRequest
    target: HostedSiteTarget | RegisteredOwnerTarget | PlannedOwnerTarget
    job_id: str
    source_root: Path
    submission_digest: str
    _invocation: str
    _expected_argv: tuple[str, ...] = field(repr=False)
    _started: str
    _duration: int
    deadline_monotonic: float
    _key: object = field(repr=False)

    def __post_init__(self):
        if self._key is not _KEY:
            _refuse()

    def __reduce__(self):
        raise TypeError('original peer job authority is supervisor-local')

    @classmethod
    def from_authenticated_peer(cls, peer, request, target, *, job_id, expected_argv):
        """expected_argv is the trusted dispatcher reconstruction of the command.

        No client-selected executable, path or shell wrapper is trusted. The
        dispatcher must select its fixed installed worker command and compare
        every original operation argument with this retained digest.
        """
        if (type(peer) is not AuthenticatedOwnerPeer or type(request) not in {BaselineRequest, OwnerWriterRequest, OwnerPreparationRequest}
                or type(target) not in {HostedSiteTarget, RegisteredOwnerTarget, PlannedOwnerTarget}
                or (type(request) is OwnerPreparationRequest) != (type(target) is PlannedOwnerTarget)):
            _refuse()
        try:
            peer.require_current()
            peer.require_target(target)
            owner = peer.owner
            _require_target(owner, target)
        except (OSError, ValueError, RuntimeError):
            _refuse()
        evidence = read_owner_job_evidence(owner.home / 'runtime/jobs/registry.sqlite3', job_id,
                                              include_deadline=True, include_invocation=True)
        job, submitted = evidence.get('job') or {}, evidence.get('submitted') or {}
        try:
            root = Path(job['project_root'])
            duration, started_text = job['deadline_seconds'], job['started_at']
            if type(duration) is not int or not 1 <= duration <= 86400:
                _refuse()
            started = datetime.fromisoformat(started_text.replace('Z', '+00:00'))
            if started.tzinfo is None:
                _refuse()
            remaining = min(duration - (datetime.now(timezone.utc) - started).total_seconds(),
                            _kernel_remaining(evidence.get('process') or {}, duration))
            if not 0 < remaining <= duration:
                _refuse()
            result = cls(peer, request, target, job_id, root, job['request_digest'],
                invocation_digest(expected_argv), expected_argv, started_text, duration, time.monotonic() + remaining, _KEY)
            result.require_current()
            return result
        except (OSError, KeyError, ValueError, TypeError, AttributeError):
            _refuse()

    def require_input_digest(self, digest):
        """Comparison with fixed worker argv retained by the original job."""
        self.require_current()
        head = self._expected_argv[:self._expected_argv.index('--')] if '--' in self._expected_argv else self._expected_argv
        indexes = [index for index, value in enumerate(head) if value == '--input-digest']
        if (type(digest) is not str or len(indexes) != 1 or indexes[0] + 1 >= len(head)
                or head[indexes[0] + 1] != digest):
            _refuse()

    @property
    def peer(self):
        self.require_current()
        return self._peer

    @property
    def installation_binding(self):
        self.require_current()
        return self._peer.installation_binding

    @property
    def initiating_control_receipt(self):
        # This owner-peer path has no initiating ControlGate request. A future
        # tailnet dispatcher must preserve its actual in-process receipt in its
        # separate authenticated admission, never synthesize one from UID/data.
        self.require_current()
        return None

    def require_current(self):
        if self._key is not _KEY or time.monotonic() >= self.deadline_monotonic:
            _refuse()
        try:
            self._peer.require_current()
            self._peer.require_target(self.target)
            owner = self._peer.owner
        except (OSError, ValueError, RuntimeError):
            _refuse()
        evidence = read_owner_job_evidence(owner.home / 'runtime/jobs/registry.sqlite3', self.job_id,
                                              include_deadline=True, include_invocation=True)
        job, submitted, process = (evidence.get(key) or {} for key in ('job', 'submitted', 'process'))
        root_digest = 'sha256:' + hashlib.sha256(str(self.source_root).encode('utf-8')).hexdigest()
        if (evidence.get('state') != 'known' or job.get('job_id') != self.job_id
                or job.get('lifecycle') != 'running' or job.get('finished_at') is not None
                or job.get('request_digest') != self.submission_digest
                or type(self.submission_digest) is not str or not self.submission_digest
                or job.get('started_at') != self._started or job.get('deadline_seconds') != self._duration
                or submitted.get('deadline_seconds') != self._duration
                or submitted.get('version') != 1 or submitted.get('invocation_digest') != self._invocation
                or (self.request.project, self.request.environment, self.request.name) !=
                   (self.target.project, self.target.environment, self.target.name)):
            _refuse()
        if type(self.request) is not OwnerPreparationRequest and (
                self.request.copy_id, self.request.incarnation) != (self.target.copy_id, self.target.incarnation):
            _refuse()
        expected = {'request_id': self.request.request_id, 'project_root': str(self.source_root),
                    'source_identity': root_digest, 'source_commit': self.target.source_revision,
                    'target_kind': 'local', 'remote_name': None}
        if (any(job.get(key) != value or submitted.get(key) != value for key, value in expected.items())
                or not job.get('project_identity') or job.get('project_identity') != submitted.get('project_identity')
                or job.get('source_dirty_digest') or submitted.get('source_dirty_digest')):
            _refuse()
        try:
            if (not self.source_root.is_absolute() or self.source_root != self.source_root.resolve(strict=True)
                    or self.source_root == Path('/')):
                _refuse()
            info = self.source_root.lstat()
            if (not stat.S_ISDIR(info.st_mode) or info.st_uid != owner.uid
                    or stat.S_IMODE(info.st_mode) & 0o022):
                _refuse()
            pid, group = process.get('child_pid'), process.get('child_pgid')
            if (type(pid) is not int or pid != self._peer.pid or type(group) is not int or group <= 0
                    or os.getpgid(pid) != group):
                _refuse()
            observed = capture_process_identity(pid)
            if (observed is None or not is_boot_session_identity(observed.host_boot_id)
                    or observed.host_boot_id != process.get('host_boot_id')
                    or observed.start_identity != process.get('child_start_identity')):
                _refuse()
            checkout = Path(_git(self.source_root, 'rev-parse', '--show-toplevel'))
            if ((type(self.target) in {RegisteredOwnerTarget, PlannedOwnerTarget} and checkout != self.target.checkout_root)
                    or (self.source_root != checkout and checkout not in self.source_root.parents)
                    or _git(self.source_root, 'rev-parse', 'HEAD') != self.target.source_revision
                    or _git(self.source_root, 'status', '--porcelain', '--untracked-files=all')):
                _refuse()
        except (OSError, ValueError, RuntimeError):
            _refuse()
        _require_target(owner, self.target)
        if time.monotonic() >= self.deadline_monotonic:
            _refuse()


def require_original_peer_admission(admission) -> "OwnerJobOperation":
    """Revalidate the sealed original and return its genuine operation wrapper.

    The wrapper retains this exact admission, so cancellation, process reuse,
    source drift and original deadline are rechecked on every subsequent use.
    """
    if type(admission) is not OriginalPeerAdmission:
        _refuse()
    admission.require_current()
    if type(admission.request) is OwnerPreparationRequest:
        _refuse()
    from .baselines.operations import OwnerJobOperation, _KEY as operation_key
    operation = OwnerJobOperation(admission._peer.owner, admission.request, admission.job_id,
        admission.source_root, admission.target.source_revision, admission.submission_digest,
        admission.deadline_monotonic, operation_key, admission)
    operation.require()
    return operation


# Exact type alias preserves existing imports; there is one private issuer.
OriginalPeerJob = OriginalPeerAdmission


@dataclass(frozen=True, repr=False)
class _PreparedPeerOperation:
    original: OriginalPeerAdmission
    target: PreparedOwnerTarget
    request: OwnerWriterRequest
    _key: object = field(repr=False)

    def __post_init__(self):
        if self._key is not _KEY:
            _refuse()

    @property
    def job_id(self):
        return self.original.job_id

    @property
    def source_root(self):
        return self.original.source_root

    @property
    def submission_digest(self):
        return self.original.submission_digest

    @property
    def deadline_monotonic(self):
        return self.original.deadline_monotonic

    def require_original(self):
        """Original invocation observation only; not a credential/writer grant."""
        if self._key is not _KEY or type(self.original) is not OriginalPeerAdmission:
            _refuse()
        self.original.require_current()
        if (type(self.original.request) is not OwnerPreparationRequest
                or type(self.original.target) is not PlannedOwnerTarget
                or self.target.plan != self.original.target
                or (self.request.name, self.request.project, self.request.environment, self.request.request_id) !=
                   (self.original.request.name, self.original.request.project,
                    self.original.request.environment, self.original.request.request_id)
                or (self.request.copy_id, self.request.incarnation, self.request.action) !=
                   (self.target.copy_id, self.target.incarnation, 'apply')):
            _refuse()

    def require_current(self):
        self.require_original()
        self.target.require_current()

    def __reduce__(self):
        raise TypeError('prepared original operation is supervisor-local')


def bind_prepared_owner_operation(admission, *, target: PreparedOwnerTarget):
    """Bind the original metadata invocation only after genuine committed keys.

    The receipt remains inside target and is revalidated alongside the original
    kernel peer/job at every use. TargetPreparationEvidence alone cannot call it.
    """
    if type(admission) is not OriginalPeerAdmission or type(target) is not PreparedOwnerTarget:
        _refuse()
    request = OwnerWriterRequest(target.name, target.project, target.environment,
        target.incarnation, target.copy_id, 'apply', admission.request.request_id)
    prepared = _PreparedPeerOperation(admission, target, request, _KEY)
    prepared.require_current()
    from .baselines.operations import OwnerJobOperation, _KEY as operation_key
    operation = OwnerJobOperation(admission.peer.owner, request, admission.job_id,
        admission.source_root, target.source_revision, admission.submission_digest,
        admission.deadline_monotonic, operation_key, prepared)
    operation.require()
    return operation
