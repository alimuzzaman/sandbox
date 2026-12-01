"""Cleanup of WordPress exec containers (job kind ``wordpress-exec``).

A WordPress exec job runs its argv in one one-off container of the wp
service, in the job's own Compose project. The container carries three
labels: the job ID (``sandbox.job``), a random nonce for that one launch
(``sandbox.job.binding``) and the registry that owns the job
(``sandbox.job.registry``, a digest of its path).

The job removes its own container (by its nonce label) when the command
ends. Anything that survives that (a crash, a killed child, a create that
lands late) is removed by ``sweep``: every container labelled for this
registry whose job is no longer running, or is unknown to the registry, and
that is older than a short grace period. The sweep runs at the start and end
of every exec job's supervisor, in ``sb job-reconcile`` (and MCP
``job_reconcile``), and at most once a minute from a controller's startup
reconcile. It removes only by label, never by name, and is safe to run
again at any time. A container can therefore outlive its job until the next
sweep; the job itself never waits for it.

A per-instance lock (``exec_instance_locks``), taken at admission and freed
with the job's leases, keeps two exec jobs from running in one instance
whatever their workspace labels.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path

BOUND_KINDS = frozenset({"wordpress-exec"})
RECEIPT_NAME = "exec-container.json"
OVERRIDE_NAME = "exec-service.json"
RECEIPT_MAX_BYTES = 4096
GRACE_SECONDS = 60.0
STARTUP_SWEEP_SECONDS = 60.0
_TERMINAL = frozenset({"succeeded", "failed", "timed_out", "cancelled", "interrupted"})


def project_name(job_id: str) -> str:
    """The job's own Compose project, apart from the stack's."""
    from .models import validate_job_id
    return "sandbox-exec-" + validate_job_id(job_id)


def registry_scope(registry_path) -> str:
    """The label value naming one job registry: a digest of its resolved path."""
    resolved = os.path.realpath(str(registry_path))
    return hashlib.sha256(resolved.encode()).hexdigest()[:24]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


# -- receipts (command outcome only) ----------------------------------------

def write_receipt(path, record: dict) -> None:
    """Atomically record the command's outcome for the job's supervisor."""
    if not path:
        return
    target = str(path)
    temporary = f"{target}.{os.getpid()}.tmp"
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w") as handle:
        json.dump({"schema": 1, **record}, handle, sort_keys=True)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, target)


def read_receipt(path) -> dict | None:
    try:
        raw = Path(path).read_bytes()
    except OSError:
        return None
    try:
        record = json.loads(raw) if len(raw) <= RECEIPT_MAX_BYTES else None
    except ValueError:
        record = None
    return record if isinstance(record, dict) and record.get("schema") == 1 else None


# -- the sweep --------------------------------------------------------------

def _age_seconds(created: str, now: float) -> float | None:
    """Seconds since Docker's RFC 3339 ``Created`` time, None when unreadable."""
    text = (created or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    head, dot, rest = text.partition(".")
    if dot:
        # Docker reports nanoseconds; Python parses at most microseconds.
        fraction = re.match(r"\d*", rest).group(0)
        text = f"{head}.{fraction[:6].ljust(6, '0')}{rest[len(fraction):]}"
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    if moment.tzinfo is None:
        return None
    return now - moment.timestamp()


def _lifecycles(repository, job_ids) -> dict:
    """Each job's lifecycle; None for a job the registry does not know."""
    found = {}
    with repository.transaction() as connection:
        for job_id in job_ids:
            row = connection.execute("SELECT lifecycle FROM jobs WHERE job_id=?",
                                     (job_id,)).fetchone()
            found[job_id] = row[0] if row else None
    return found


def sweep(repository, *, grace_seconds: float = GRACE_SECONDS, ended_job: str | None = None,
          now: float | None = None) -> dict:
    """Remove this registry's exec containers whose job is no longer running.

    A container is removed when its job is terminal or unknown to the
    registry and it is older than ``grace_seconds``. ``ended_job`` (the job
    whose supervisor just finished it) has its own containers removed at any
    age once it is terminal. Only containers labelled for this registry are
    listed, and each is removed by ID. Returns ``{"removed": [...], "kept":
    n, "error": None | str}``; Docker being unavailable is an error, never
    an exception.
    """
    from sandbox import core
    result = {"removed": [], "kept": 0, "error": None}
    try:
        listed = core.exec_labelled_containers(registry_scope(repository.path))
    except (Exception, SystemExit) as exc:  # noqa: BLE001 - a sweep never fails its caller
        # SystemExit: a remote-only controller refuses local engine calls.
        result["error"] = str(exc)[:200] or type(exc).__name__
        return result
    if listed is None:
        result["error"] = "Docker did not answer"
        return result
    if not listed:
        return result
    try:
        lifecycles = _lifecycles(repository, {item["job_id"] for item in listed if item["job_id"]})
    except Exception as exc:  # noqa: BLE001 - an unreadable registry removes nothing
        result["error"] = f"the job registry could not be read: {str(exc)[:200]}"
        return result
    moment = time.time() if now is None else now
    doomed = []
    for item in listed:
        lifecycle = lifecycles.get(item["job_id"]) if item["job_id"] else None
        if lifecycle is not None and lifecycle not in _TERMINAL:
            result["kept"] += 1
            continue
        age = _age_seconds(item["created"], moment)
        if (ended_job is not None and item["job_id"] == ended_job and lifecycle in _TERMINAL) or (
                age is not None and age >= grace_seconds):
            doomed.append(item["id"])
        else:
            result["kept"] += 1
    if doomed:
        try:
            result["removed"] = core.exec_remove_containers(doomed)
        except (Exception, SystemExit) as exc:  # noqa: BLE001 - the next sweep retries
            result["error"] = str(exc)[:200] or type(exc).__name__
    return result


def sweep_quietly(repository, **options) -> dict | None:
    """``sweep`` where nothing may fail: a supervisor's start and end."""
    try:
        return sweep(repository, **options)
    except (Exception, SystemExit):  # noqa: BLE001 - the next sweep retries
        return None


def startup_sweep(repository) -> dict | None:
    """``sweep`` from a controller's startup reconcile, at most once a minute.

    Skipped (None) when this registry has never run an exec job, or when a
    sweep started within ``STARTUP_SWEEP_SECONDS``, so status reads stay fast.
    """
    try:
        with repository.transaction() as connection:
            if connection.execute("SELECT 1 FROM jobs WHERE kind IN (%s) LIMIT 1" % ",".join(
                    "?" * len(BOUND_KINDS)), tuple(BOUND_KINDS)).fetchone() is None:
                return None
        stamp = Path(repository.path).parent / "exec-sweep.stamp"
        try:
            if time.time() - stamp.stat().st_mtime < STARTUP_SWEEP_SECONDS:
                return None
        except FileNotFoundError:
            pass
        stamp.touch()
    except Exception:  # noqa: BLE001 - a startup sweep never fails its caller
        return None
    return sweep_quietly(repository)


def reconcile_into(result: dict, repository, **options) -> dict:
    """Add a sweep's outcome (``options`` as for ``sweep``) to a global reconcile result."""
    if isinstance(result, dict) and repository is not None:
        swept = sweep_quietly(repository, **options)
        if swept is not None:
            result["exec_containers_removed"] = swept["removed"]
            if swept["error"]:
                result["exec_sweep_error"] = swept["error"]
    return result


# -- the per-instance admission lock -----------------------------------------

def instance_lock_key(project_root: str, label: str | None) -> str:
    """The execution host's lock on one instance: its project root and label."""
    root = os.path.realpath(str(project_root))
    return "wp-exec-" + hashlib.sha256(f"{root}\0{label or 'default'}".encode()).hexdigest()[:24]


def _ensure_locks(connection) -> None:
    connection.execute(
        "CREATE TABLE IF NOT EXISTS exec_instance_locks ("
        "lock_key TEXT PRIMARY KEY, job_id TEXT NOT NULL REFERENCES jobs(job_id) ON DELETE CASCADE, "
        "acquired_at TEXT NOT NULL)")


def _locks_exist(connection) -> bool:
    return connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='exec_instance_locks'"
    ).fetchone() is not None


def _lock_holder(connection, key: str) -> str | None:
    if not _locks_exist(connection):
        return None
    row = connection.execute("SELECT job_id FROM exec_instance_locks WHERE lock_key=?",
                             (key,)).fetchone()
    return row[0] if row else None


def _row_argv(row: dict) -> list:
    for field, pick in (("submission_json", lambda value: value.get("argv")),
                        ("command_json", lambda value: value)):
        try:
            value = pick(json.loads(row.get(field) or "null") or {})
        except (TypeError, ValueError, AttributeError):
            continue
        if isinstance(value, list) and all(isinstance(item, str) for item in value):
            return value
    return []


def row_lock_key(row: dict) -> str:
    """The instance lock key of a job row: its project root and instance label.

    A local job re-enters exec with ``--in-instance --project-dir ROOT --label
    L`` (the instance it resolved); a remote job runs at its staged workspace
    root with the default label, as host-local exec there does.
    """
    argv = _row_argv(row)

    def option(name):
        if "--in-instance" in argv and name in argv[:-1]:
            return argv[argv.index(name) + 1]
        return None
    return instance_lock_key(option("--project-dir") or row["project_root"], option("--label"))


def claim_instance(connection, row: dict) -> str | None:
    """Take the instance lock for this admission, or say who holds it."""
    _ensure_locks(connection)
    key = row_lock_key(row)
    holder = _lock_holder(connection, key)
    if holder is not None and holder != row["job_id"]:
        return f"instance is busy with WordPress exec job {holder}; wait for it to finish"
    if holder is None:
        connection.execute("INSERT INTO exec_instance_locks(lock_key, job_id, acquired_at) "
                           "VALUES(?,?,?)", (key, row["job_id"], _now()))
    return None


def release_instance(connection, job_id: str) -> None:
    if _locks_exist(connection):
        connection.execute("DELETE FROM exec_instance_locks WHERE job_id=?", (job_id,))


def release_terminal_instances(connection) -> None:
    """Free the instance locks of ended or deleted jobs."""
    if not _locks_exist(connection):
        return
    connection.execute(
        "DELETE FROM exec_instance_locks WHERE job_id NOT IN (SELECT job_id FROM jobs "
        "WHERE lifecycle IN ('accepted','queued','running','cancelling'))")
