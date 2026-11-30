"""Container cessation for WordPress exec jobs (job kind ``wordpress-exec``).

A WordPress exec job runs its argv in one one-off container of the wp
service. The container outlives its docker client, so a job that may have
started one keeps its workspace lease until Docker itself shows that no
container of the job is left. This module is the one place that rule lives;
the supervisor, ``sb job-reconcile`` and the registry's terminal, release and
reaper guards all call it.

Docker is the source of truth:

* The supervisor records the binding before the child starts
  (``exec_container_bound``): the daemon identity (``docker info`` ID plus
  its endpoint), a random binding nonce and the hash of a one-time launch
  token. Every container the child creates carries the labels
  ``sandbox.job=<job id>`` and ``sandbox.job.binding=<nonce>``.
* The child may create a container only with the token, which the
  supervisor writes to a pipe only after it has persisted the child's
  identity and recorded ``exec_launch_authorized``. A job never authorized
  cannot have a container; an authorized one has a recorded launcher.
* A proof (``exec_container_removed``) is recorded only by the supervisor or
  a reconciler, after the launcher is proven gone, from two empty listings of
  the binding label on the recorded daemon, a settle interval apart. It must
  name the current binding and the fence generation it was planned under.
  The child's receipt reports the command outcome only; it is never a proof.

The workspace lease stays the scheduler's; a separate per-instance lock
(``exec_instance_locks``), taken at admission, keeps two exec jobs from
running in one instance whatever their workspace labels.

Keep this module out of the protocol shape sources: it writes only registry
rows, never controller-to-runtime payloads.
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import secrets
import select
import time
from datetime import datetime, timezone
from pathlib import Path

BOUND_KINDS = frozenset({"wordpress-exec"})
BOUND = "exec_container_bound"
AUTHORIZED = "exec_launch_authorized"
REMOVED = "exec_container_removed"
ATTEMPT = "exec_cleanup_attempt"
FENCE = "supervisor_stop_uncertain"
CLEANUP_REASON = "exec_container_cleanup_unverified"
RECONCILED_REASON = "exec_container_reconciled"
RECEIPT_NAME = "exec-container.json"
RECEIPT_MAX_BYTES = 4096
REFUSAL = "owned work cessation is uncertain; retain job authority"
SETTLE_SECONDS = 2.0
RETRY_SECONDS = 60.0
GATE_SECONDS = 30.0
_ACTIVE = ("running", "cancelling")
_TOKEN_BYTES = 32


def container_name(job_id: str) -> str:
    """The name the job's container gets; for reading only, never ownership."""
    from .models import validate_job_id
    return "sandbox-exec-" + validate_job_id(job_id)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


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


# -- events -----------------------------------------------------------------

def _events(connection, job_id: str, kind: str) -> list[tuple[int, dict]]:
    rows = connection.execute(
        "SELECT sequence, payload_json FROM job_events WHERE job_id=? AND kind=? "
        "ORDER BY sequence", (job_id, kind)).fetchall()
    events = []
    for sequence, payload in rows:
        try:
            value = json.loads(payload)
        except (TypeError, ValueError):
            value = {}
        events.append((int(sequence), value if isinstance(value, dict) else {}))
    return events


def _last(connection, job_id: str, kind: str):
    events = _events(connection, job_id, kind)
    return events[-1] if events else None


def _insert_event(connection, job_id: str, kind: str, payload: dict) -> int:
    sequence = int(connection.execute(
        "SELECT COALESCE(MAX(sequence), -1) + 1 FROM job_events WHERE job_id=?",
        (job_id,)).fetchone()[0])
    connection.execute(
        "INSERT INTO job_events(job_id, sequence, kind, occurred_at, payload_json) VALUES(?,?,?,?,?)",
        (job_id, sequence, kind, _now(), json.dumps(payload, sort_keys=True)))
    return sequence


def _binding(connection, job_id: str) -> dict | None:
    bound = _last(connection, job_id, BOUND)
    return bound[1] if bound is not None else None


def binding(repository, job_id: str) -> dict | None:
    with repository.transaction() as connection:
        return _binding(connection, job_id)


def _valid_proof(payload: dict, current: dict | None) -> bool:
    return (current is not None and payload.get("binding") == current.get("binding")
            and payload.get("removed_verified") is True)


def authority_refusal(connection, job_id: str) -> str | None:
    """Why this job may not become terminal or release a lease, or None.

    Runs inside the registry's own transaction. A stop fence holds until a
    newer valid proof; a bound container holds until any valid proof. A
    proof is valid only for the current binding.
    """
    current = _binding(connection, job_id)
    proofs = [sequence for sequence, payload in _events(connection, job_id, REMOVED)
              if _valid_proof(payload, current)]
    fence = _last(connection, job_id, FENCE)
    if fence is not None and not any(sequence > fence[0] for sequence in proofs):
        return REFUSAL
    if current is not None and not proofs:
        return REFUSAL
    return None


def fence_generation(connection, job_id: str) -> int:
    return len(_events(connection, job_id, FENCE))


# -- binding and launch authorization ---------------------------------------

def daemon_identity() -> dict | None:
    """The daemon this process's docker talks to, or None when it cannot answer."""
    try:
        from sandbox.core import exec_daemon_identity
        return exec_daemon_identity()
    except (Exception, SystemExit):  # noqa: BLE001 - no daemon means no launch
        return None


def bind(repository, job_id: str, daemon: dict) -> tuple[dict, str]:
    """Record the binding before the child starts; returns ``(binding, token)``."""
    token = secrets.token_hex(_TOKEN_BYTES // 2)
    value = {"container": container_name(job_id), "binding": secrets.token_hex(16),
             "daemon_id": daemon["daemon_id"], "endpoint": daemon["endpoint"],
             "token_sha256": _digest(token)}
    repository.append_event(job_id, BOUND, value)
    return value, token


def authorize(repository, job_id: str, value: dict) -> None:
    """Allow the child's launch; call only after its identity is persisted."""
    repository.append_event(job_id, AUTHORIZED, {"binding": value["binding"]})


def _authorized(connection, job_id: str, current: dict | None) -> bool:
    return current is not None and any(
        payload.get("binding") == current.get("binding")
        for _sequence, payload in _events(connection, job_id, AUTHORIZED))


def read_gate(descriptor, *, timeout: float = GATE_SECONDS) -> str | None:
    """The launch token the supervisor writes to the child's gate pipe, or None."""
    try:
        fd = int(descriptor)
    except (TypeError, ValueError):
        return None
    data = b""
    end = time.monotonic() + timeout
    try:
        while len(data) < _TOKEN_BYTES:
            remaining = end - time.monotonic()
            if remaining <= 0 or not select.select([fd], [], [], remaining)[0]:
                return None
            chunk = os.read(fd, _TOKEN_BYTES - len(data))
            if not chunk:
                return None
            data += chunk
    except OSError:
        return None
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)
    token = data.decode("ascii", "replace")
    return token if len(token) == _TOKEN_BYTES and all(c in "0123456789abcdef" for c in token) else None


def instance_lock_key(project_root: str, label: str | None) -> str:
    """The execution host's lock on one instance: its project root and label."""
    root = os.path.realpath(str(project_root))
    return "wp-exec-" + _digest(f"{root}\0{label or 'default'}")[:24]


def verify_launch(registry_path, job_id: str, token: str | None, lock_key: str):
    """``(binding, None)`` when this job may launch in this instance, else ``(None, why)``.

    The job must be running, of a bound kind, hold its workspace lease and
    the instance lock, and the token must match its authorized binding.
    """
    from .registry import JobRepository
    if not token:
        return None, "the supervisor did not authorize this launch"
    try:
        repository = JobRepository.open_existing(Path(registry_path), read_only=True)
    except Exception:  # noqa: BLE001 - an unreadable record authorizes nothing
        return None, "the job record is unavailable"
    try:
        with repository.transaction() as connection:
            row = connection.execute("SELECT kind, lifecycle FROM jobs WHERE job_id=?",
                                     (job_id,)).fetchone()
            current = _binding(connection, job_id)
            lease = connection.execute("SELECT 1 FROM workspace_leases WHERE job_id=? LIMIT 1",
                                       (job_id,)).fetchone()
            lock = _lock_holder(connection, lock_key)
            authorized = _authorized(connection, job_id, current)
    finally:
        repository.close()
    if row is None or row[0] not in BOUND_KINDS or row[1] != "running":
        return None, "the job is not a running WordPress exec job"
    if current is None or current.get("token_sha256") != _digest(token) or not authorized:
        return None, "the launch token does not match the job's binding"
    if lease is None or lock != job_id:
        return None, "the job does not hold this instance's lease and lock"
    return current, None


# -- instance locks ---------------------------------------------------------

def _ensure_locks(connection) -> None:
    connection.execute(
        "CREATE TABLE IF NOT EXISTS exec_instance_locks ("
        "lock_key TEXT PRIMARY KEY, job_id TEXT NOT NULL REFERENCES jobs(job_id) ON DELETE CASCADE, "
        "acquired_at TEXT NOT NULL)")


def _lock_holder(connection, key: str) -> str | None:
    exists = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='exec_instance_locks'").fetchone()
    if exists is None:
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
    exists = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='exec_instance_locks'").fetchone()
    if exists is not None:
        connection.execute("DELETE FROM exec_instance_locks WHERE job_id=?", (job_id,))


def release_terminal_instances(connection) -> None:
    """Free the instance locks of ended or deleted jobs that keep no fence."""
    exists = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='exec_instance_locks'").fetchone()
    if exists is None:
        return
    rows = connection.execute(
        "SELECT l.job_id FROM exec_instance_locks l LEFT JOIN jobs j ON j.job_id=l.job_id "
        "WHERE j.job_id IS NULL OR j.lifecycle NOT IN ('accepted','queued','running','cancelling')"
    ).fetchall()
    for (job_id,) in rows:
        if authority_refusal(connection, job_id) is None:
            connection.execute("DELETE FROM exec_instance_locks WHERE job_id=?", (job_id,))


# -- proofs -----------------------------------------------------------------

def record_proof(repository, job_id: str, proof: dict, *, generation: int) -> bool:
    """Record a proof planned under ``generation``; False when it no longer applies."""
    with repository.transaction(immediate=True) as connection:
        current = _binding(connection, job_id)
        if (not _valid_proof(proof, current)
                or fence_generation(connection, job_id) != generation):
            return False
        _insert_event(connection, job_id, REMOVED, proof)
    return True


def prove_absent(value: dict, *, settle: float | None = None) -> dict:
    """Remove the binding's labelled containers by ID and prove none is left.

    Call only after the launcher is proven gone: the second listing, after
    ``settle``, catches a create the dead client had already sent. Anything
    unverifiable (no Docker, another daemon, rm refused) is an unverified
    result, never an exception.
    """
    settle = SETTLE_SECONDS if settle is None else settle
    checks = []
    for attempt in range(2):
        try:
            from sandbox.core import exec_remove_owned
            result = dict(exec_remove_owned(value))
        except (Exception, SystemExit) as exc:  # noqa: BLE001 - proof failure, not a crash
            result = {"removed_verified": False, "removed": [],
                      "detail": f"{type(exc).__name__}: {str(exc)[:200]}"}
        checks.append(result)
        if result.get("removed_verified") is not True:
            return {"binding": value["binding"], "removed_verified": False,
                    "source": "docker", "checks": checks}
        if attempt == 0 and settle > 0:
            time.sleep(settle)
    return {"binding": value["binding"], "daemon_id": value["daemon_id"],
            "removed_verified": True, "source": "docker", "checks": checks}


def never_launched_proof(value: dict) -> dict:
    return {"binding": value["binding"], "removed_verified": True, "source": "never_authorized"}


def _process_gone(pid) -> bool:
    """The PID is absent, or an exited process its launcher never reaped.

    A supervisor launched by a long-lived process (an MCP server, a test)
    stays a zombie of that process; it runs nothing.
    """
    from .process import process_absence_proven
    if type(pid) is not int or pid <= 1:
        return False
    if process_absence_proven(pid):
        return True
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(") ", 1)[1][:1]
    except (OSError, IndexError):
        return False
    return state == "Z"


def _job_environment_running(job_id: str) -> bool:
    """A same-user process whose readable environment names this job (Linux).

    Catches a launcher that left the job's process group, such as a compose
    plugin started under ``setsid``. Unreadable environments are skipped; the
    supervisor's own scan is the stricter one (supervisor._normal_exit_unproven).
    """
    proc = Path("/proc")
    if not proc.is_dir():
        return False
    marker = ("SANDBOX_DURABLE_JOB_ID=" + job_id).encode()
    for directory in proc.iterdir():
        if not directory.name.isdigit() or int(directory.name) == os.getpid():
            continue
        try:
            if directory.stat().st_uid != os.geteuid():
                continue
            if marker in (directory / "environ").read_bytes().split(b"\0"):
                return True
        except OSError:
            continue
    return False


def launcher_gone(process: dict, *, with_child: bool = True, job_id: str | None = None) -> bool:
    """True only when the recorded supervisor (and child, and its group) are gone.

    A reused PID or a missing record keeps the answer False, and so does any
    process still carrying the job's ID in its environment.
    """
    pids = [process.get("supervisor_pid")] + ([process.get("child_pid")] if with_child else [])
    pgid = process.get("child_pgid")
    if any(type(pid) is not int or pid <= 1 for pid in pids):
        return False
    if with_child and (type(pgid) is not int or pgid <= 1):
        return False
    for _ in range(2):
        if not all(_process_gone(pid) for pid in pids):
            return False
        if with_child:
            try:
                os.killpg(pgid, 0)
            except ProcessLookupError:
                pass
            except OSError:
                return False
            else:
                return False
    return not (with_child and job_id is not None and _job_environment_running(job_id))


# -- fence and settlement ---------------------------------------------------

@contextlib.contextmanager
def settling(repository, job_id: str):
    """Serialize settlement of one job across processes."""
    folder = Path(repository.path).parent / "exec-settle"
    folder.mkdir(mode=0o700, exist_ok=True)
    descriptor = os.open(folder / f"{job_id}.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)


def mark_unverified(repository, job_id: str, detail: dict, *, exit_code=None) -> bool:
    """Fence an active job and record why, without ending it; False if it already ended.

    The registry refuses a terminal state behind the fence and the lease
    reaper skips fenced jobs, so the lease stays held.
    """
    with repository.transaction(immediate=True) as connection:
        row = connection.execute("SELECT lifecycle FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        if row is None or row[0] not in _ACTIVE:
            return False
        fence = _last(connection, job_id, FENCE)
        current = _binding(connection, job_id)
        newer = any(sequence > fence[0] for sequence, payload in _events(connection, job_id, REMOVED)
                    if _valid_proof(payload, current)) if fence is not None else True
        if fence is None or newer:
            _insert_event(connection, job_id, FENCE, {
                "owned_work_stopped": False, "stop_error": None,
                "termination_reason": CLEANUP_REASON, **detail})
        now = _now()
        connection.execute(
            "UPDATE jobs SET lifecycle='cancelling', termination_reason=?, health='orphaned', "
            "result_json=?, exit_code=COALESCE(?, exit_code), updated_at=? "
            "WHERE job_id=? AND lifecycle IN ('running','cancelling')",
            (CLEANUP_REASON, json.dumps(detail, sort_keys=True), exit_code, now, job_id))
    return True


def hold_unresolved(repository, job_id: str) -> None:
    """A bound job whose supervisor is lost: report it cancelling, keep its lease.

    Database only, so status reads stay fast; ``sb job-reconcile`` proves
    the container gone later.
    """
    with contextlib.suppress(Exception):
        if binding(repository, job_id) is not None:
            mark_unverified(repository, job_id, {"reason": "supervisor_lost"})


def hold_if_lost(repository, job_id: str) -> None:
    """``hold_unresolved`` for an active bound job whose recorded supervisor is gone.

    Database and one ``kill(pid, 0)`` only. Covers a supervisor that died
    before it published its child, which the health classifier reports as
    still launching.
    """
    with contextlib.suppress(Exception):
        with repository.transaction() as connection:
            row = connection.execute("SELECT kind, lifecycle, termination_reason FROM jobs "
                                     "WHERE job_id=?", (job_id,)).fetchone()
        if (row is None or row[0] not in BOUND_KINDS or row[1] not in _ACTIVE
                or (row[1] == "cancelling" and row[2] == CLEANUP_REASON)):
            return
        pid = (repository.snapshot(job_id).get("process") or {}).get("supervisor_pid")
        if _process_gone(pid):
            hold_unresolved(repository, job_id)


def _plan(repository, job_id: str) -> tuple[dict | None, str | None]:
    snapshot = repository.snapshot(job_id)
    if snapshot.get("kind") not in BOUND_KINDS:
        return None, "the job is not a WordPress exec job"
    with repository.transaction() as connection:
        current = _binding(connection, job_id)
        authorized = _authorized(connection, job_id, current)
        generation = fence_generation(connection, job_id)
        refusal = authority_refusal(connection, job_id)
    if current is None:
        return None, "the job recorded no container binding"
    process = snapshot.get("process") or {}
    plan = {"job_id": job_id, "kind": snapshot["kind"], "lifecycle": snapshot["lifecycle"],
            "binding": current["binding"], "container": current.get("container"),
            "daemon_id": current.get("daemon_id"), "endpoint": current.get("endpoint"),
            "authorized": authorized, "generation": generation, "fenced": refusal is not None,
            "process": {key: process.get(key) for key in (
                "host_boot_id", "supervisor_pid", "supervisor_start_identity",
                "child_pid", "child_pgid", "child_start_identity")}}
    if snapshot["lifecycle"] not in _ACTIVE:
        return plan, None if refusal is None else "the job is terminal but still fenced"
    if not launcher_gone(process, with_child=authorized, job_id=job_id):
        return plan, ("the job's supervisor or command is still running; wait or cancel it"
                      if authorized else "the job's supervisor is still running")
    return plan, None


def digest(plan: dict) -> str:
    return "sha256:" + hashlib.sha256(json.dumps(
        plan, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def settle(repository, job_id: str, *, scheduler=None, settle_seconds: float | None = None,
           expected_plan: str | None = None) -> dict:
    """Prove a launcher-less job's containers gone, then end it and free its lease.

    Serialized per job. Unproven: the job is fenced with the reason recorded
    and keeps its lease.
    """
    from .models import Lifecycle
    with settling(repository, job_id):
        plan, problem = _plan(repository, job_id)
        if plan is None or problem is not None:
            return {"ok": False, "job_id": job_id, "status": "refused", "reason": problem}
        if plan["lifecycle"] not in _ACTIVE:
            return {"ok": True, "job_id": job_id, "status": "already_settled"}
        if expected_plan is not None and digest(plan) != expected_plan:
            return {"ok": False, "job_id": job_id, "status": "refused",
                    "reason": "the job changed since the plan; plan again"}
        value = {key: plan[key] for key in ("binding", "daemon_id", "endpoint")}
        if not plan["authorized"]:
            proof = never_launched_proof(value)
        else:
            repository.append_event(job_id, ATTEMPT, {"at": time.time()})
            proof = prove_absent(value, settle=settle_seconds)
        if proof["removed_verified"] is not True:
            mark_unverified(repository, job_id, {"binding": plan["binding"],
                                                 "checks": proof["checks"]})
            return {"ok": False, "job_id": job_id, "status": "unverified",
                    "container": plan["container"], "checks": proof["checks"]}
        if not record_proof(repository, job_id, proof, generation=plan["generation"]):
            return {"ok": False, "job_id": job_id, "status": "refused",
                    "reason": "the job's fence or binding changed; plan again"}
        repository.transition(job_id, Lifecycle.INTERRUPTED, termination_reason=RECONCILED_REASON,
            output_completeness="partial", expected_lifecycles=frozenset(_ACTIVE),
            result_json=json.dumps({"reconciled": True, "owned_work_stopped": True,
                                    "proof": proof["source"]}, sort_keys=True))
        if scheduler is not None:
            scheduler.release(job_id)
        else:
            repository.release_leases(job_id)
    return {"ok": True, "job_id": job_id, "status": "released", "container": plan["container"],
            "proof": proof["source"]}


def reconcile_active(repository, *, scheduler=None, retry_seconds: float | None = None) -> list[str]:
    """Settle active WordPress exec jobs whose launcher is gone; a bounded background step.

    Run by ``sb job-reconcile``, never by status reads or service startup.
    A job whose last Docker attempt failed is retried after ``retry_seconds``.
    """
    with repository.transaction() as connection:
        rows = connection.execute(
            "SELECT job_id FROM jobs WHERE kind IN ({}) AND lifecycle IN (?,?)".format(
                ",".join("?" * len(BOUND_KINDS))), (*sorted(BOUND_KINDS), *_ACTIVE)).fetchall()
    retry_seconds = RETRY_SECONDS if retry_seconds is None else retry_seconds
    released = []
    for (job_id,) in rows:
        with repository.transaction() as connection:
            attempt = _last(connection, job_id, ATTEMPT)
        if attempt is not None and time.time() - float(attempt[1].get("at") or 0) < retry_seconds:
            continue
        try:
            result = settle(repository, job_id, scheduler=scheduler)
        except ValueError:
            continue
        if result.get("status") == "released":
            released.append(job_id)
            from sandbox.application.workspace_service import finalize_terminal_workspace
            with contextlib.suppress(Exception):
                finalize_terminal_workspace(repository, job_id, None)
    return released


def reconcile_into(result: dict, service) -> dict:
    """Run ``reconcile_active`` after a global reconcile; add what it released."""
    repository = getattr(service, "repository", None)
    if repository is not None and isinstance(result, dict):
        try:
            released = reconcile_active(repository, scheduler=getattr(service, "scheduler", None))
        except Exception:  # noqa: BLE001 - the next reconcile retries
            released = []
        result.setdefault("interrupted", []).extend(released)
    return result


def recovery(repository, job_id: str, *, confirm: bool = False,
             expected_plan: str | None = None) -> dict:
    """``sb job-reconcile --job-id`` for a WordPress exec job: plan, then confirm."""
    plan, problem = _plan(repository, job_id)
    if plan is None:
        return {"ok": False, "job_id": job_id, "status": "refused", "reason": problem}
    plan_digest = digest(plan)
    result = {"ok": problem is None, "job_id": job_id, "container": plan["container"],
              "plan_digest": plan_digest, "lifecycle": plan["lifecycle"], "fenced": plan["fenced"],
              "authorized": plan["authorized"],
              "status": "refused" if problem else "planned", "requires_confirm": problem is None}
    if problem is not None:
        result["reason"] = problem
        return result
    if plan["lifecycle"] not in _ACTIVE:
        return {**result, "status": "already_settled", "requires_confirm": False}
    if not confirm:
        return result
    if expected_plan != plan_digest:
        return {**result, "ok": False, "status": "refused",
                "reason": "the job changed since the plan; plan again"}
    outcome = settle(repository, job_id, expected_plan=plan_digest)
    if outcome.get("status") == "released":
        from sandbox.application.workspace_service import finalize_terminal_workspace
        with contextlib.suppress(Exception):
            finalize_terminal_workspace(repository, job_id, None)
    return {**result, **outcome, "requires_confirm": False}
