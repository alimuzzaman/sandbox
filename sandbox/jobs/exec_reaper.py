"""Cleanup of WordPress exec containers (job kind ``wordpress-exec``).

A WordPress exec job runs its argv in one one-off container of the wp
service, in the job's own Compose project (``sandbox-exec-<job>``, service
``exec``). The container carries four labels: the job ID (``sandbox.job``),
a random nonce for that one launch (``sandbox.job.binding``), the job kind
(``sandbox.job.kind``) and the ID of the registry that owns the job
(``sandbox.job.registry``: a random value stored once in that registry's
database, so a registry recreated at the same path has a new one).

The job removes its own container (by its nonce label) when the command
ends. Anything that survives that (a crash, a killed child, a create that
lands late, a failed removal) is removed by ``sweep``. A sweep considers
only containers that carry the whole label set for this registry and whose
Compose project and service labels are the job's own; anything else is
ignored. Of those it removes the ones whose job is no longer running or is
unknown to the registry, once they are older than a grace period (60 s). The
job whose supervisor just ended has its own containers removed at any age.
A removal that fails is retried by the next eligible sweep.

The sweep runs when an exec job's supervisor finishes, in
``sb job-reconcile`` (and MCP ``job_reconcile``), and, at most once a minute,
in a detached process started by a controller's startup reconcile, so
status and cancel never wait for Docker. It removes only by label, never by
name, and is safe to run again at any time. A container can therefore
outlive its job until the next sweep; the job itself never waits for it.

A per-instance lock (``exec_instance_locks``), taken at admission and freed
with the job's leases, keeps two exec jobs from running in one instance
whatever their workspace labels.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

BOUND_KINDS = frozenset({"wordpress-exec"})
RECEIPT_NAME = "exec-container.json"
OVERRIDE_NAME = "exec-service.json"
RECEIPT_MAX_BYTES = 4096
GRACE_SECONDS = 60.0
STARTUP_SWEEP_SECONDS = 60.0
STAMP_NAME = "exec-sweep.stamp"
_ID = re.compile(r"[0-9a-f]{32}")
_ROOT = Path(__file__).resolve().parents[2]
_TERMINAL = frozenset({"succeeded", "failed", "timed_out", "cancelled", "interrupted"})


def project_name(job_id: str) -> str:
    """The job's own Compose project, apart from the stack's."""
    from .models import validate_job_id
    return "sandbox-exec-" + validate_job_id(job_id)


def registry_id(repository, *, create: bool = True) -> str | None:
    """This registry's ID: a random value stored once in its own database.

    Exec containers carry it as their ``sandbox.job.registry`` label. It is
    not derived from the path, so a registry recreated at the same path (or
    a test's) never claims another's containers. ``create=False`` only reads
    it: None when the registry has none yet.
    """
    select_id = "SELECT registry_id FROM exec_registry_identity WHERE singleton=1"
    with repository.transaction() as connection:
        exists = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='exec_registry_identity'"
        ).fetchone() is not None
        row = connection.execute(select_id).fetchone() if exists else None
    if row is None and create:
        with repository.transaction(immediate=True) as connection:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS exec_registry_identity ("
                "singleton INTEGER PRIMARY KEY CHECK (singleton = 1), registry_id TEXT NOT NULL)")
            connection.execute("INSERT OR IGNORE INTO exec_registry_identity(singleton, registry_id) "
                               "VALUES(1, ?)", (uuid.uuid4().hex,))
            row = connection.execute(select_id).fetchone()
    value = row[0] if row else None
    return value if isinstance(value, str) and _ID.fullmatch(value) else None


def job_lifecycle(registry_path, job_id: str) -> str | None:
    """The job's durable lifecycle, read once and read-only; None when unreadable."""
    try:
        uri = Path(registry_path).resolve().as_uri() + "?mode=ro"
        connection = sqlite3.connect(uri, uri=True, timeout=5)
        try:
            row = connection.execute("SELECT lifecycle FROM jobs WHERE job_id=?",
                                     (job_id,)).fetchone()
        finally:
            connection.close()
    except (sqlite3.Error, OSError, ValueError):
        return None
    return row[0] if row and isinstance(row[0], str) else None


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


def is_exec_container(item: dict, registry: str) -> bool:
    """Whether a listed container carries this registry's whole exec label set.

    Job, nonce, kind and registry labels, plus Compose project and service
    labels that are the job's own (``sandbox-exec-<job>``, ``exec``). A
    container missing any of them is not the sweep's.
    """
    from sandbox import core
    try:
        project = project_name(item.get("job_id"))
    except Exception:  # noqa: BLE001 - not a job ID
        return False
    return (item.get("registry") == registry and item.get("kind") in BOUND_KINDS
            and isinstance(item.get("binding"), str) and _ID.fullmatch(item["binding"]) is not None
            and item.get("project") == project and item.get("service") == core.EXEC_SERVICE)


def _result(**fields) -> dict:
    return {"removed": [], "failed": [], "kept": 0, "ignored": 0, "error": None, **fields}


def sweep(repository, *, grace_seconds: float = GRACE_SECONDS, ended_job: str | None = None,
          now: float | None = None) -> dict:
    """Remove this registry's exec containers whose job is no longer running.

    Only containers with this registry's whole exec label set count
    (``is_exec_container``); others are ``ignored``. One is removed when its
    job is terminal or unknown to the registry and it is older than
    ``grace_seconds``. ``ended_job`` (the job whose supervisor just finished
    it) has its own containers removed at any age once it is terminal. Each
    is removed by ID. Returns ``{"removed", "failed", "kept", "ignored",
    "error"}``: ``failed`` lists each container Docker did not remove, with
    its error, and the next sweep retries it. Docker being unavailable is an
    ``error``, never an exception.
    """
    from sandbox import core
    result = _result()
    try:
        registry = registry_id(repository, create=False)
    except Exception as exc:  # noqa: BLE001 - an unreadable registry removes nothing
        result["error"] = f"the job registry could not be read: {str(exc)[:200]}"
        return result
    if registry is None:
        # This registry never launched an exec container.
        return result
    try:
        listed = core.exec_labelled_containers(registry)
    except (Exception, SystemExit) as exc:  # noqa: BLE001 - a sweep never fails its caller
        # SystemExit: a remote-only controller refuses local engine calls.
        result["error"] = str(exc)[:200] or type(exc).__name__
        return result
    if listed is None:
        result["error"] = "Docker did not answer"
        return result
    candidates = [item for item in listed if is_exec_container(item, registry)]
    result["ignored"] = len(listed) - len(candidates)
    if not candidates:
        return result
    try:
        lifecycles = _lifecycles(repository, {item["job_id"] for item in candidates})
    except Exception as exc:  # noqa: BLE001 - an unreadable registry removes nothing
        result["error"] = f"the job registry could not be read: {str(exc)[:200]}"
        return result
    moment = time.time() if now is None else now
    doomed = []
    for item in candidates:
        lifecycle = lifecycles.get(item["job_id"])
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
            removal = core.exec_remove_containers(doomed)
        except (Exception, SystemExit) as exc:  # noqa: BLE001 - the next sweep retries
            result["error"] = str(exc)[:200] or type(exc).__name__
            return result
        result["removed"] = removal["removed"]
        result["failed"] = removal["failed"]
        if removal["failed"]:
            result["error"] = f"{len(removal['failed'])} container(s) were not removed"
    return result


def sweep_quietly(repository, **options) -> dict:
    """``sweep`` where nothing may raise: the outcome, or an ``error`` saying why not."""
    try:
        return sweep(repository, **options)
    except (Exception, SystemExit) as exc:  # noqa: BLE001 - the next sweep retries
        return _result(error=str(exc)[:200] or type(exc).__name__)


def sweep_stopped_exec(job_id: str, registry: str) -> None:
    """Remove this supervisor's exec containers after it proved the child stopped.

    Used when a busy registry prevents publishing the terminal state. The
    supervisor supplies the registry identity it bound before launching the
    child. This path never touches another job or releases job leases.
    """
    from sandbox import core

    try:
        listed = core.exec_labelled_containers(registry) or ()
        owned = [item["id"] for item in listed
                 if item.get("job_id") == job_id and is_exec_container(item, registry)]
        if owned:
            core.exec_remove_containers(owned)
    except (Exception, SystemExit):
        # The regular sweep retries after the registry can be read again.
        pass


def _ran_exec_jobs(repository) -> bool:
    with repository.transaction() as connection:
        return connection.execute("SELECT 1 FROM jobs WHERE kind IN (%s) LIMIT 1" % ",".join(
            "?" * len(BOUND_KINDS)), tuple(BOUND_KINDS)).fetchone() is not None


def _claim_startup_sweep(stamp: Path) -> bool:
    """Claim this minute's startup sweep: one process at a time, never blocking."""
    descriptor = os.open(stamp, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return False
        try:
            last = float(os.read(descriptor, 64).decode().strip())
        except (UnicodeDecodeError, ValueError):
            last = 0.0
        now = time.time()
        if 0 <= now - last < STARTUP_SWEEP_SECONDS:
            return False
        os.lseek(descriptor, 0, os.SEEK_SET)
        os.ftruncate(descriptor, 0)
        os.write(descriptor, f"{now}\n".encode())
        return True
    finally:
        os.close(descriptor)


def startup_sweep(repository) -> bool:
    """Start a sweep in a detached process from a controller's startup reconcile.

    Every command that opens the job services (status and cancel included)
    reaches this, so it never waits for Docker: it claims the sweep (one
    process at a time, at most once every ``STARTUP_SWEEP_SECONDS``) and
    starts ``main`` in its own session. False when skipped: this registry
    never ran an exec job, another process holds the claim, or a sweep was
    claimed within the minute.
    """
    try:
        if not _ran_exec_jobs(repository):
            return False
        if not _claim_startup_sweep(Path(repository.path).parent / STAMP_NAME):
            return False
        subprocess.Popen(
            [sys.executable, "-c", "from sandbox.jobs.exec_reaper import main; raise SystemExit(main())",
             str(repository.path)],
            cwd=str(_ROOT), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True)
    except Exception:  # noqa: BLE001 - a startup sweep never fails its caller
        return False
    return True


def main(argv=None) -> int:
    """One sweep of the registry at ``argv[0]`` (the detached startup sweep)."""
    from .registry import JobRepository
    arguments = sys.argv[1:] if argv is None else list(argv)
    if len(arguments) != 1:
        return 2
    repository = JobRepository.open_existing(Path(arguments[0]))
    try:
        swept = sweep_quietly(repository)
    finally:
        close = getattr(repository, "close", None)
        if callable(close):
            close()
    return 1 if swept["error"] else 0


def reconcile_into(result: dict, repository, **options) -> dict:
    """Add the outcome of the sweep run here (``options`` as for ``sweep``) to a reconcile result.

    Ended jobs' labelled containers (``labelled_containers``) go in the same
    pass and the same lists.
    ``exec_containers_removed`` lists the containers this sweep removed,
    ``exec_sweep_failures`` each one Docker did not remove (with its error),
    and ``exec_sweep_error`` why the sweep did not finish.
    """
    if isinstance(result, dict) and repository is not None:
        from . import labelled_containers
        swept = sweep_quietly(repository, **options)
        labelled = labelled_containers.remove_for_ended_jobs(repository)
        swept = {"removed": [*(swept.get("removed") or []), *labelled["removed"]],
                 "failed": [*(swept.get("failed") or []), *labelled["failed"]],
                 "error": swept.get("error") or labelled["error"]}
        result["exec_containers_removed"] = swept.get("removed") or []
        if swept.get("failed"):
            result["exec_sweep_failures"] = swept["failed"]
        if swept.get("error"):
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
    L`` (the instance it resolved); a remote job's wrapper runs the inner
    exec with ``--project-dir`` its staged workspace root and ``--label
    default``, without ambient selectors, so this is that same pair.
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
