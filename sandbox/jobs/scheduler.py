"""Transactional execution leases and deterministic isolated workspace labels."""

from __future__ import annotations

import hashlib
import itertools
import json
import os
import re
import secrets
import shutil
import threading
from bisect import bisect_left
from collections.abc import Callable
from datetime import datetime, timedelta, timezone

from sandbox.config.job_scheduler import (
    DEFAULT_POLICY, JobSchedulerConfigError, JobSchedulerPolicy, fast_lane_slots_from_env,
    short_lane_slots_from_env,
)
from . import exec_reaper


_SAFE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


# Why one admission was refused (spec 083). A drain continues past refusals
# that concern only that job and stops at the host-wide ones.
REFUSAL_KINDS = frozenset({"admitted", "workspace", "order", "capacity", "floor", "policy"})
HOST_WIDE_REFUSALS = frozenset({"capacity", "floor", "policy"})


# The queue reason names the cause (decision 0015). Rows queued before that
# keep the one shared reason, which admission still reads as waiting for a slot.
LEGACY_BUSY_REASON = "workspace_or_capacity_busy"
_BUSY_REASONS = {"workspace": "workspace_busy", "order": "queue_order",
                 "capacity": "capacity_busy", "floor": "resource_floor",
                 "admitted": LEGACY_BUSY_REASON}
INSTANCE_BUSY_REASON = "instance_busy"
BUSY_QUEUE_REASONS = frozenset({LEGACY_BUSY_REASON, INSTANCE_BUSY_REASON,
                                *(reason for kind, reason in _BUSY_REASONS.items()
                                  if kind != "admitted")})


class WorkspaceBusy(RuntimeError):
    queue_reason = LEGACY_BUSY_REASON

    def __init__(self, message: str = "", *, kind: str = "workspace",
                 reason: str | None = None) -> None:
        super().__init__(message)
        if kind not in REFUSAL_KINDS:
            raise ValueError(f"unknown admission refusal kind: {kind!r}")
        self.kind = kind
        if kind in _BUSY_REASONS:
            self.queue_reason = reason or _BUSY_REASONS[kind]


class SchedulerPolicyInvalid(WorkspaceBusy):
    """Admission waits because this host's ``jobs.scheduler`` config is invalid.

    The job stays queued with the config error code as its queue reason, so a
    typo in the host config is visible and never silently widens admission.
    """

    def __init__(self, error: JobSchedulerConfigError) -> None:
        super().__init__(f"{error.code}: {error}", kind="policy")
        self.queue_reason = error.code


def _host_machine_config() -> dict:
    from sandbox.core._config import ConfigParseError, load_config
    try:
        return load_config()
    except (SystemExit, OSError, ConfigParseError):  # die() exits on a missing sandbox.yml.
        raise JobSchedulerConfigError(
            "host machine config is unreadable", "job_policy_config_unreadable") from None


def host_scheduler_policy() -> JobSchedulerPolicy:
    """Read ``jobs.scheduler`` from this host's own machine config."""
    from sandbox.config.job_scheduler import machine_job_scheduler_provider
    return machine_job_scheduler_provider(_host_machine_config())


def matrix_workspace_label(*, project_identity: str, parent_job_id: str,
                           cell: dict[str, object], attempt: int = 1) -> str:
    """Stable <=21-char label, unique across concurrent project/matrix cells."""
    canonical = "|".join(f"{key}={cell[key]!s}" for key in sorted(cell))
    digest = hashlib.sha256(f"{project_identity}|{parent_job_id}|{attempt}|{canonical}".encode()).hexdigest()[:14]
    prefix = re.sub(r"[^a-z0-9]+", "-", "-".join(str(value) for _, value in sorted(cell.items())).lower()).strip("-")[:6] or "cell"
    return f"m-{prefix}-{digest}"[:21]


def check_host_policy_write(policy: JobSchedulerPolicy) -> None:
    """Refuse before a local write when the base config would keep the block invalid.

    ``sandbox.local.yml`` is deep-merged over the checked-in ``sandbox.yml``,
    so a bad key there survives a local write; only fixing that file repairs it.
    """
    from sandbox.config.job_scheduler import machine_job_scheduler_provider
    from sandbox.core._config import CONFIG, deep_merge
    merged = deep_merge(_host_machine_config(), {"jobs": {"scheduler": policy.as_mapping()}})
    try:
        machine_job_scheduler_provider(merged)
    except JobSchedulerConfigError as exc:
        raise JobSchedulerConfigError(
            f"{CONFIG.name} keeps jobs.scheduler invalid ({exc.code}): {exc}; fix it there",
            "job_policy_invalid_base_config") from None


# Fast lane (decision 0002): a short original ``server-exec`` job may take one
# of ``SANDBOX_JOB_FAST_LANE_SLOTS`` reserved slots beyond ``max_parallel``.
# Reserved slots are stored with negative numbers so every existing reader of
# ``host_capacity_leases`` still sees one row per held slot. The count is not
# part of ``JobSchedulerPolicy``: the policy is a v28 wire and config shape.
FAST_LANE_MAX_DEADLINE_SECONDS = 120
_FAST_LANE_KIND = "server-cli"
_FAST_LANE_LABEL = "server-exec"
_FAST_LANE_MARKER = "server_cli.exec_service"
# Short owner control commands: ``host follow`` commands that only read or flag
# the server's follow store, and ``kick``, one bounded poll. They wait behind
# follow builds otherwise. The command is the stored fixed argv (installed
# ``sb``, then the command), and the marker is the binding only the fixed server CLI contract records.
_FAST_LANE_CONTROL_LABEL = "server-cli"
_FAST_LANE_CONTROL_MARKER = "server_cli.target_identity"
FAST_LANE_CONTROL_COMMANDS = frozenset(
    ("host", "follow", action) for action in ("status", "pause", "resume", "run-now", "kick", "key"))

# Short lane (decision 0015): a top-level exec job whose enforced deadline is
# at most SHORT_LANE_MAX_DEADLINE_SECONDS may take one of
# SANDBOX_JOB_SHORT_LANE_SLOTS reserved slots beyond max_parallel, so a
# seconds-long step never waits behind long applies. The deadline and the
# cancel grace, which the supervisor enforces, bound how long a lane slot is
# held (330 s at most); what the job does is not inspected. Its slots are
# numbered from -(SHORT_LANE_SLOT_BASE + 1) down, so they never collide with
# the fast lane's -1..-MAX_FAST_LANE_SLOTS.
SHORT_LANE_MAX_DEADLINE_SECONDS = 300
SHORT_LANE_MAX_GRACE_SECONDS = 30
SHORT_LANE_KINDS = frozenset({"exec"})
SHORT_LANE_SLOT_BASE = 100
# The same rule as SQL, for the scan of older short jobs.
_SHORT_LANE_SQL = (
    f"j.kind IN ({','.join(repr(kind) for kind in sorted(SHORT_LANE_KINDS))}) "
    "AND j.target_kind='local' AND j.parent_job_id IS NULL "
    f"AND j.deadline_seconds BETWEEN 1 AND {SHORT_LANE_MAX_DEADLINE_SECONDS} "
    f"AND j.cancel_grace_seconds <= {SHORT_LANE_MAX_GRACE_SECONDS}")

_LANE_SLOTS = {"normal": "h.slot > 0",
               "fast": f"h.slot < 0 AND h.slot > -{SHORT_LANE_SLOT_BASE}",
               "short": f"h.slot <= -{SHORT_LANE_SLOT_BASE}"}


def _held_slots(connection, *, lane: str) -> int:
    return int(connection.execute(
        "SELECT COUNT(*) FROM host_capacity_leases h JOIN jobs j ON j.job_id=h.job_id "
        "WHERE j.lifecycle IN (?,?,?,?) AND " + _LANE_SLOTS[lane], _ACTIVE).fetchone()[0])


def short_lane_eligible(connection, job_id: str) -> bool:
    """The stored job is a top-level local exec job with a short deadline and grace.

    Reads the accepted row only: the deadline and the cancel grace are the
    ones the supervisor enforces, so a job admitted here holds its slot for at
    most :data:`SHORT_LANE_MAX_DEADLINE_SECONDS` plus
    :data:`SHORT_LANE_MAX_GRACE_SECONDS`.
    """
    row = connection.execute(
        "SELECT kind, target_kind, parent_job_id, deadline_seconds, cancel_grace_seconds "
        "FROM jobs WHERE job_id=?", (job_id,)).fetchone()
    if row is None:
        return False
    kind, target_kind, parent, deadline, grace = tuple(row)
    return (kind in SHORT_LANE_KINDS and target_kind == "local" and parent is None
            and all(isinstance(value, int) and not isinstance(value, bool) for value in (deadline, grace))
            and 1 <= deadline <= SHORT_LANE_MAX_DEADLINE_SECONDS
            and grace <= SHORT_LANE_MAX_GRACE_SECONDS)


def fast_lane_eligible(connection, job_id: str) -> bool:
    """The stored job record is a short top-level original server exec, or a
    short top-level server CLI ``host follow`` control command.

    Reads the accepted row, never caller metadata: the deadline is the one the
    supervisor enforces, so a job admitted here holds its slot for at most
    :data:`FAST_LANE_MAX_DEADLINE_SECONDS` plus the kill grace.
    """
    row = connection.execute(
        "SELECT kind, workspace_label, target_kind, parent_job_id, deadline_seconds, "
        "execution_policy_provenance_json, command_json FROM jobs WHERE job_id=?", (job_id,)).fetchone()
    if row is None:
        return False
    kind, label, target_kind, parent, deadline, provenance, command = tuple(row)
    if (kind != _FAST_LANE_KIND or label not in (_FAST_LANE_LABEL, _FAST_LANE_CONTROL_LABEL)
            or target_kind != "local"
            or parent is not None or isinstance(deadline, bool) or not isinstance(deadline, int)
            or not 1 <= deadline <= FAST_LANE_MAX_DEADLINE_SECONDS):
        return False
    try:
        values = json.loads(provenance or "{}")
    except (TypeError, ValueError):
        return False
    if not isinstance(values, dict):
        return False
    if label == _FAST_LANE_LABEL:
        return isinstance(values.get(_FAST_LANE_MARKER), str)
    try:
        argv = json.loads(command or "[]")
    except (TypeError, ValueError):
        return False
    return (isinstance(values.get(_FAST_LANE_CONTROL_MARKER), str) and isinstance(argv, list)
            and tuple(argv[1:4]) in FAST_LANE_CONTROL_COMMANDS)


def capacity_view(connection, policy: JobSchedulerPolicy,
                  error: JobSchedulerConfigError | None = None) -> dict:
    """Slots held by active jobs against ``policy``; read-only.

    ``in_use`` and ``available`` count the ``max_parallel`` slots only; the
    reserved fast lane is :func:`fast_lane_view`. The key set is a wire shape
    older clients read, so it does not grow here. With an invalid host policy
    admission is refused, so nothing is available.
    """
    in_use = _held_slots(connection, lane="normal")
    queued = int(connection.execute(
        "SELECT COUNT(*) FROM jobs WHERE lifecycle='queued'").fetchone()[0])
    return {
        **policy.as_mapping(),
        "in_use": in_use,
        "available": 0 if error is not None else max(0, policy.max_parallel - in_use),
        "queued": queued,
        "policy_error": error.code if error is not None else None,
    }


def fast_lane_view(connection, slots: int,
                   error: JobSchedulerConfigError | None = None, *,
                   short_slots: int = 0,
                   short_error: JobSchedulerConfigError | None = None) -> dict:
    """Reserved fast-lane (decision 0002) and short-lane (decision 0015) slots
    and how many are held; read-only.

    Server-local inspection only: no ``job-policy`` or capacity payload
    carries it, so older controllers never see these keys.
    """
    return {"fast_lane_slots": slots,
            "fast_lane_in_use": _held_slots(connection, lane="fast"),
            "fast_lane_error": error.code if error is not None else None,
            "short_lane_slots": short_slots,
            "short_lane_in_use": _held_slots(connection, lane="short"),
            "short_lane_error": short_error.code if short_error is not None else None}


def capacity_line(view: dict) -> str:
    """One human line for a :func:`capacity_view` mapping (possibly remote-derived)."""
    def number(key):
        value = view.get(key)
        return value if isinstance(value, int) and not isinstance(value, bool) else "?"
    line = (f"job slots: {number('in_use')}/{number('max_parallel')} in use, "
            f"{number('queued')} queued (floors {number('min_free_memory_mb')} MB memory, "
            f"{number('min_free_disk_mb')} MB disk)")
    error = view.get("policy_error")
    if isinstance(error, str) and re.fullmatch(r"[a-z_]{1,64}", error):
        line += f"; admission refused: {error}"
    return line


_ACTIVE = ("accepted", "queued", "running", "cancelling")


def workspace_compatible(connection, row, *, parallel_safe: bool) -> bool:
    """The workspace-sharing rule of admission, shared with the order gate."""
    row = dict(row)
    active = connection.execute(
        "SELECT l.* FROM workspace_leases l JOIN jobs j ON j.job_id=l.job_id "
        "WHERE l.target_namespace=? AND l.project_identity=? AND l.workspace_label=? "
        "AND j.lifecycle IN (?,?,?,?)",
        (JobScheduler.namespace(row), row["project_identity"], row["workspace_label"], *_ACTIVE),
    ).fetchall()
    if not active:
        return True
    compatible = parallel_safe and all(bool(item["parallel_safe"]) for item in active)
    requested_generation = row.get("sync_generation_id")
    if requested_generation is not None:
        compatible = compatible and all(
            item["sync_generation_id"] == requested_generation
            and item["source_access"] == "managed_read_only"
            for item in active
        )
    return compatible


_CANDIDATES = (
    "SELECT j.* FROM jobs j WHERE j.lifecycle='queued' "
    "AND j.queue_reason IN (" + ",".join(f"'{reason}'" for reason in sorted(BUSY_QUEUE_REASONS)) + ") "
    "AND (j.accepted_at < ? OR (j.accepted_at = ? AND j.job_id < ?)) "
    "AND j.kind NOT IN ('matrix','plan') "
    "AND NOT EXISTS (SELECT 1 FROM jobs c WHERE c.parent_job_id=j.job_id) "
    "AND NOT EXISTS (SELECT 1 FROM workspace_leases l WHERE l.job_id=j.job_id) "
    "AND NOT EXISTS (SELECT 1 FROM host_capacity_leases h WHERE h.job_id=j.job_id) "
    "ORDER BY j.accepted_at, j.job_id"
)


_SHORT_CANDIDATES = _CANDIDATES.replace("ORDER BY", "AND " + _SHORT_LANE_SQL + " ORDER BY")


def _compatible_candidates(connection, row, query=_CANDIDATES):
    key = (row["accepted_at"], row["accepted_at"], row["job_id"])
    for candidate in connection.execute(query, key).fetchall():
        own_parallel_safe = bool(candidate["parallel_safe"]) or candidate["workspace_mode"] == "isolated"
        if workspace_compatible(connection, candidate, parallel_safe=own_parallel_safe):
            yield candidate


def _older_candidates(connection, row, query=_CANDIDATES):
    """Older queued jobs that could take a free slot now (contracts/admission.md)."""
    return (candidate["job_id"] for candidate in _compatible_candidates(connection, row, query))


def older_candidate(connection, row) -> str | None:
    """The oldest job that must be admitted before ``row``, or None."""
    return next(_older_candidates(connection, row), None)


def older_short_lane_candidate(connection, row) -> str | None:
    """The oldest waiting short-lane job that must take a lane slot before ``row``."""
    return next(_older_candidates(connection, row, _SHORT_CANDIDATES), None)


def borrows_parent_slot(connection, row) -> bool:
    """A nested job runs on its waiting parent's host slot instead of taking another.

    Parents that hold every slot while waiting on their children would otherwise
    deadlock the host. One slot covers one line of nested jobs (see
    ``slot_handover``), so a parent fanning out children in parallel still takes
    slots for the rest.
    """
    from .slot_handover import _holder_path, may_borrow
    if not may_borrow(connection, row):
        return False
    # A reserved fast-lane slot is never lent: it is sized for one short exec.
    holder, _ = _holder_path(connection, str(dict(row)["parent_job_id"]))
    slot = connection.execute(
        "SELECT slot FROM host_capacity_leases WHERE job_id=?", (holder,)).fetchone()
    return slot is not None and int(slot[0]) > 0


class JobScheduler:
    def __init__(self, repository, *, max_parallel: int = DEFAULT_POLICY.max_parallel,
                 min_free_memory_mb: int = DEFAULT_POLICY.min_free_memory_mb,
                 min_free_disk_mb: int = DEFAULT_POLICY.min_free_disk_mb,
                 fast_lane_slots: int | None = None,
                 short_lane_slots: int | None = None,
                 policy_loader: Callable[[], JobSchedulerPolicy] | None = None) -> None:
        self.repository = repository
        self.max_parallel = max_parallel
        self.min_free_memory_mb = min_free_memory_mb
        self.min_free_disk_mb = min_free_disk_mb
        # None reads SANDBOX_JOB_FAST_LANE_SLOTS at each admission and view;
        # an integer pins the count (tests, embedded schedulers).
        self.fast_lane_slots = fast_lane_slots
        self.fast_lane_error: JobSchedulerConfigError | None = None
        self.short_lane_slots = short_lane_slots
        self.short_lane_error: JobSchedulerConfigError | None = None
        # With a loader, the policy is re-read before every admission and view,
        # so a config change applies to the next admission without a restart.
        self.policy_loader = policy_loader
        self.policy_error: JobSchedulerConfigError | None = None
        # Per thread, so a drain reads the refusal of the admission it just ran.
        self._local = threading.local()

    @property
    def last_refusal(self) -> str | None:
        return getattr(self._local, "refusal", None)

    @last_refusal.setter
    def last_refusal(self, kind: str | None) -> None:
        self._local.refusal = kind

    def _refuse(self, error: WorkspaceBusy) -> WorkspaceBusy:
        self.last_refusal = error.kind
        return error

    def _refresh_policy(self) -> None:
        if self.policy_loader is None:
            return
        try:
            policy = self.policy_loader()
        except JobSchedulerConfigError as exc:
            self.policy_error = exc
            return
        self.policy_error = None
        self.max_parallel = policy.max_parallel
        self.min_free_memory_mb = policy.min_free_memory_mb
        self.min_free_disk_mb = policy.min_free_disk_mb

    def _fast_lane_slots(self) -> int:
        """Reserved slots now; an invalid environment value reserves none."""
        if self.fast_lane_slots is not None:
            self.fast_lane_error = None
            return self.fast_lane_slots
        try:
            slots = fast_lane_slots_from_env()
        except JobSchedulerConfigError as exc:
            self.fast_lane_error = exc
            return 0
        self.fast_lane_error = None
        return slots

    def _short_lane_slots(self) -> int:
        """Reserved short-lane slots now; an invalid environment value reserves none."""
        if self.short_lane_slots is not None:
            self.short_lane_error = None
            return self.short_lane_slots
        try:
            slots = short_lane_slots_from_env()
        except JobSchedulerConfigError as exc:
            self.short_lane_error = exc
            return 0
        self.short_lane_error = None
        return slots

    def lane_has_room(self, job_id: str) -> bool:
        """The job may take a reserved fast-lane or short-lane slot, and one is free."""
        connection = self.repository.connection
        if fast_lane_eligible(connection, job_id):
            return _held_slots(connection, lane="fast") < self._fast_lane_slots()
        if short_lane_eligible(connection, job_id):
            return _held_slots(connection, lane="short") < self._short_lane_slots()
        return False

    def capacity(self) -> dict:
        """Effective slot policy and slots in use, for list and diagnostics views."""
        self._refresh_policy()
        policy = JobSchedulerPolicy(self.max_parallel, self.min_free_memory_mb,
                                    self.min_free_disk_mb)
        return capacity_view(self.repository.connection, policy, self.policy_error)

    def fast_lane(self) -> dict:
        """Reserved server-exec slots and their use, beside :meth:`capacity`."""
        slots = self._fast_lane_slots()
        short = self._short_lane_slots()
        return fast_lane_view(self.repository.connection, slots, self.fast_lane_error,
                              short_slots=short, short_error=self.short_lane_error)

    def _resource_floor_available(self) -> bool:
        """Conservative host admission check; Docker gets stricter instance limits."""
        try:
            disk_mb = shutil.disk_usage(self.repository.path.parent).free // (1024 * 1024)
            if disk_mb < self.min_free_disk_mb:
                return False
        except OSError:
            return False
        try:
            with open("/proc/meminfo") as meminfo:
                available = next((line for line in meminfo if line.startswith("MemAvailable:")), None)
            if available is not None and int(available.split()[1]) // 1024 < self.min_free_memory_mb:
                return False
        except (OSError, ValueError):
            # Non-Linux hosts do not expose MemAvailable; disk and the slot
            # limit remain active there.
            pass
        return True

    @staticmethod
    def namespace(row: dict) -> str:
        remote = row.get("remote_name") or "local"
        return f"{row['target_kind']}:{remote}:{row['project_identity']}"

    def acquire(self, row: dict, *, parallel_safe: bool = False) -> None:
        namespace = self.namespace(row)
        now = datetime.now(timezone.utc)
        expiry = (now + timedelta(seconds=max(60, int(row["deadline_seconds"])))).isoformat()
        self.last_refusal = None
        self._refresh_policy()
        if self.policy_error is not None:
            raise self._refuse(SchedulerPolicyInvalid(self.policy_error))
        with self.repository.transaction(immediate=True) as connection:
            # Terminal jobs can finish without a later status read. Reap those
            # leases before admission so completed work cannot block a new job.
            self._reap_stale_locked(connection, now=now)
            # A job another caller already admitted is left alone: re-admitting
            # it would fail the unique slot row and the generic error path would
            # then release the winner's leases (spec 083 FR-015).
            current = connection.execute(
                "SELECT lifecycle FROM jobs WHERE job_id=?", (row["job_id"],)).fetchone()
            if (current is not None and current[0] not in _ACTIVE) or connection.execute(
                    "SELECT 1 FROM workspace_leases WHERE job_id=? UNION ALL "
                    "SELECT 1 FROM host_capacity_leases WHERE job_id=? LIMIT 1",
                    (row["job_id"], row["job_id"])).fetchone() is not None:
                raise self._refuse(WorkspaceBusy("job is already admitted", kind="admitted"))
            if not self._resource_floor_available():
                raise self._refuse(WorkspaceBusy("host resource floor is not available", kind="floor"))
            if not workspace_compatible(connection, row, parallel_safe=parallel_safe):
                raise self._refuse(WorkspaceBusy(
                    f"workspace {row['workspace_label']!r} is busy; use an isolated label or wait"))
            if row.get("kind") in exec_reaper.BOUND_KINDS:
                # One WordPress exec job per instance on this host, whatever
                # its workspace label or which controller submitted it.
                busy = exec_reaper.claim_instance(connection, row)
                if busy is not None:
                    raise self._refuse(WorkspaceBusy(busy, reason=INSTANCE_BUSY_REASON))
            borrow = borrows_parent_slot(connection, row)
            held = {int(value[0]) for value in connection.execute(
                "SELECT slot FROM host_capacity_leases").fetchall()}
            # Decision 0002: a short original server exec takes a free reserved
            # slot ahead of older queued jobs. It skips only the FIFO wait; the
            # floor, workspace and instance checks above already ran. With no
            # reserved slot free it queues in order like any other job.
            slot = None
            if not borrow and fast_lane_eligible(connection, row["job_id"]):
                slot = next((-number for number in range(1, self._fast_lane_slots() + 1)
                             if -number not in held), None)
            # Decision 0015: a short exec takes a free short-lane slot ahead of
            # older long jobs, but in order among short jobs (FIFO in the lane).
            elif not borrow and short_lane_eligible(connection, row["job_id"]):
                slot = next((-(SHORT_LANE_SLOT_BASE + number)
                             for number in range(1, self._short_lane_slots() + 1)
                             if -(SHORT_LANE_SLOT_BASE + number) not in held), None)
                if slot is not None and older_short_lane_candidate(connection, row) is not None:
                    raise self._refuse(WorkspaceBusy(
                        "an older short job is waiting for the short lane", kind="order"))
            if slot is None and not borrow:
                slots = {value for value in held if value > 0}
                # Count held slots rather than probing 1..max: after the limit is
                # lowered, high-numbered slots still held must keep counting.
                # Capacity is checked before order, so a job behind a full host
                # says capacity_busy, not queue_order (decision 0015).
                if len(slots) >= self.max_parallel:
                    raise self._refuse(WorkspaceBusy(
                        "host capacity is busy; retry when a running job finishes",
                        kind="capacity"))
                if older_candidate(connection, row) is not None:
                    raise self._refuse(WorkspaceBusy(
                        "an older queued job is waiting for this host", kind="order"))
                slot = next(candidate for candidate in itertools.count(1) if candidate not in slots)
            lease_id = secrets.token_hex(16)
            timestamp = now.isoformat()
            connection.execute(
                "INSERT INTO workspace_leases(lease_id,target_namespace,project_identity,workspace_label,job_id,mode,parallel_safe,sync_generation_id,source_access,acquired_at,expires_at,heartbeat_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (lease_id, namespace, row["project_identity"], row["workspace_label"],
                 row["job_id"], row["workspace_mode"], int(parallel_safe),
                 row.get("sync_generation_id"), row.get("source_access"),
                 timestamp, expiry, timestamp),
            )
            if slot is not None:
                connection.execute(
                    "INSERT INTO host_capacity_leases(slot,job_id,acquired_at,heartbeat_at) "
                    "VALUES(?,?,?,?)", (slot, row["job_id"], timestamp, timestamp))

    def queued_in_order(self, *, after: tuple[str, str] | None = None,
                        limit: int = 500) -> list[tuple[str, str]]:
        """One page of ``(accepted_at, job_id)`` of queued jobs, oldest first."""
        accepted_at, job_id = after or ("", "")
        return [(str(item[0]), str(item[1])) for item in self.repository.connection.execute(
            "SELECT accepted_at, job_id FROM jobs WHERE lifecycle='queued' "
            "AND kind NOT IN ('matrix','plan') "
            "AND (accepted_at > ? OR (accepted_at = ? AND job_id > ?)) "
            "ORDER BY accepted_at, job_id LIMIT ?",
            (accepted_at, accepted_at, job_id, int(limit))).fetchall()]

    def newest_queued(self) -> tuple[str, str] | None:
        """``(accepted_at, job_id)`` of the newest queued job, or None."""
        row = self.repository.connection.execute(
            "SELECT accepted_at, job_id FROM jobs WHERE lifecycle='queued' "
            "AND kind NOT IN ('matrix','plan') "
            "ORDER BY accepted_at DESC, job_id DESC LIMIT 1").fetchone()
        return None if row is None else (str(row[0]), str(row[1]))

    def free_slots(self) -> int:
        """``max_parallel`` slots free under the last loaded policy (fast lane excluded)."""
        return max(0, self.max_parallel - _held_slots(self.repository.connection, lane="normal"))

    def refresh_policy(self) -> None:
        self._refresh_policy()

    def record_queue_reason(self, job_id: str, reason: str) -> None:
        """Record why a still-queued job waits; nothing else changes."""
        with self.repository.transaction(immediate=True) as connection:
            connection.execute(
                "UPDATE jobs SET queue_reason=? WHERE job_id=? AND lifecycle='queued' "
                "AND IFNULL(queue_reason,'') <> ?", (reason, job_id, reason))

    def record_snapshot_reason(self, snapshot: dict) -> None:
        """Record a status read's reason; sync launches own theirs (claim/reset)."""
        if snapshot.get("sync_relationship_id") is None and snapshot.get("queue_reason"):
            self.record_queue_reason(snapshot["job_id"], snapshot["queue_reason"])

    def is_nested(self, job_id: str) -> bool:
        """The job has a parent (one indexed lookup; the cheap pre-check of a full drain)."""
        row = self.repository.connection.execute(
            "SELECT parent_job_id FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        return row is not None and row[0] is not None

    def can_borrow(self, job_id: str) -> bool:
        """The queued job would run on its parent's slot (see borrows_parent_slot)."""
        row = self.repository.connection.execute(
            "SELECT job_id, parent_job_id FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        return row is not None and borrows_parent_slot(self.repository.connection, row)

    def holds_slot(self, job_id: str) -> bool:
        return self.repository.connection.execute(
            "SELECT 1 FROM host_capacity_leases WHERE job_id=?", (job_id,)).fetchone() is not None

    def is_admitted(self, job_id: str) -> bool:
        """The job holds a workspace lease (with its own slot or a borrowed one)."""
        return self.repository.connection.execute(
            "SELECT 1 FROM workspace_leases WHERE job_id=?", (job_id,)).fetchone() is not None

    def is_queued(self, job_id: str) -> bool:
        row = self.repository.connection.execute(
            "SELECT lifecycle FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        return row is not None and row[0] == "queued"

    def refresh_list_queue_positions(self, rows: list[dict]) -> None:
        """Give listed queued jobs the position ``queue_details`` gives, with one candidate read."""
        queued = [row for row in rows if row["lifecycle"] == "queued"]
        waiting = [row for row in queued if row["queue_reason"] in BUSY_QUEUE_REASONS]
        for row in queued:
            # A job that waits for a dependency has no place in the slot queue yet.
            row["queue_position"] = None
        if not waiting:
            return
        youngest = max(waiting, key=lambda row: (row["accepted_at"], row["job_id"]))
        candidates = [(item["accepted_at"], item["job_id"])
                      for item in _compatible_candidates(self.repository.connection, youngest)]
        for row in waiting:
            row["queue_position"] = bisect_left(candidates, (row["accepted_at"], row["job_id"])) + 1

    def queue_details(self, row: dict) -> dict:
        """Return bounded, advisory scheduler evidence for a queued job."""
        self._refresh_policy()
        namespace = self.namespace(row)
        lifecycle = ("accepted", "queued", "running", "cancelling")
        # Host-wide: the number of older jobs that will be admitted first.
        queued_before = sum(1 for _ in _older_candidates(self.repository.connection, {
            "accepted_at": row.get("accepted_at", ""), "job_id": row["job_id"]}))
        workspace_rows = self.repository.connection.execute(
            "SELECT l.job_id, l.workspace_label FROM workspace_leases l "
            "JOIN jobs j ON j.job_id=l.job_id "
            "WHERE l.target_namespace=? AND l.project_identity=? "
            "AND l.workspace_label=? AND j.lifecycle IN (?,?,?,?) "
            "ORDER BY l.acquired_at, l.job_id LIMIT 8",
            (namespace, row["project_identity"], row["workspace_label"], *lifecycle),
        ).fetchall()
        active_slots = self.repository.connection.execute(
            "SELECT h.job_id, j.workspace_label FROM host_capacity_leases h "
            "JOIN jobs j ON j.job_id=h.job_id "
            "WHERE j.lifecycle IN (?,?,?,?) AND h.slot > 0 "
            "ORDER BY h.acquired_at, h.job_id LIMIT 8",
            lifecycle,
        ).fetchall()
        blockers = []
        seen = set()
        candidates = (
            *workspace_rows,
            # Under an invalid policy the limit is unknown; the queue reason
            # carries the config error instead of naming slot holders.
            *(active_slots if self.policy_error is None
              and len(active_slots) >= self.max_parallel else ()),
        )
        for blocker in candidates:
            job_id = blocker[0]
            if job_id in seen or job_id == row.get("job_id"):
                continue
            seen.add(job_id)
            blockers.append({"job_id": job_id, "workspace": blocker[1]})
        return {
            "reason": row.get("queue_reason") or "queued",
            "position": int(queued_before) + 1,
            "blocking_jobs": blockers,
            "namespace": namespace,
        }

    def _reap_stale_locked(self, connection, *, now: datetime) -> list[str]:
        # Expiration cannot prove that an active process stopped using its
        # workspace. Job ownership reconciliation establishes terminal state;
        # until then keep both workspace and capacity leases, even when stale.
        rows = connection.execute(
            "SELECT l.job_id FROM workspace_leases l LEFT JOIN jobs j ON j.job_id=l.job_id "
            "WHERE j.job_id IS NULL OR j.lifecycle IN "
            "('succeeded','failed','timed_out','cancelled','interrupted')",
        ).fetchall()
        ids = [row[0] for row in rows]
        from .slot_handover import adopt_uncovered, release_slot
        for job_id in ids:
            release_slot(connection, job_id)
            connection.execute("DELETE FROM workspace_leases WHERE job_id=?", (job_id,))
        exec_reaper.release_terminal_instances(connection)
        adopt_uncovered(connection, now.isoformat())
        return ids

    def release(self, job_id: str) -> None:
        self.repository.release_leases(job_id)

    def renew(self, job_id: str, *, deadline_seconds: int) -> bool:
        """Extend an owned workspace/capacity lease while its job is observed."""
        now = datetime.now(timezone.utc)
        timestamp = now.isoformat()
        expiry = (now + timedelta(seconds=max(60, int(deadline_seconds)))).isoformat()
        with self.repository.transaction(immediate=True) as connection:
            row = connection.execute(
                "SELECT lease_id FROM workspace_leases WHERE job_id=?", (job_id,)
            ).fetchone()
            if row is None:
                return False
            connection.execute(
                "UPDATE workspace_leases SET expires_at=?, heartbeat_at=? WHERE job_id=?",
                (expiry, timestamp, job_id),
            )
            connection.execute(
                "UPDATE host_capacity_leases SET heartbeat_at=? WHERE job_id=?",
                (timestamp, job_id),
            )
        return True

    def reconcile_stale(self, *, now: datetime | None = None) -> list[str]:
        """Release terminal or missing-job leases, never unresolved active work."""
        now = now or datetime.now(timezone.utc)
        with self.repository.transaction(immediate=True) as connection:
            return self._reap_stale_locked(connection, now=now)

    def active(self, *, namespace: str | None = None) -> list[dict]:
        query = "SELECT * FROM workspace_leases"
        args = ()
        if namespace:
            query += " WHERE target_namespace=?"; args = (namespace,)
        return [dict(row) for row in self.repository.connection.execute(query, args).fetchall()]
