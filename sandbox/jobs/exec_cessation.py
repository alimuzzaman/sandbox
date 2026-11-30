"""Container cessation for WordPress exec jobs (job kind ``wordpress-exec``).

A WordPress exec job runs its argv in one named one-off container of the wp
service. The container outlives its docker client, so a job that may have
started one keeps its workspace lease until that exact container is proven
gone. This module is the one place that rule lives; the supervisor, startup
reconciliation, ``sb job-reconcile --job-id`` and the registry's terminal and
release guards all call it.

Two job events carry the state in the job record:

``exec_container_bound``
    Written by the supervisor before the child starts. It names the container
    (``sandbox-exec-<job id>``). From then on the job may become terminal, or
    release its leases, only after a proof.
``exec_container_removed``
    The proof: the receipt of a verified removal, or a Docker check that found
    the name absent twice, a settle interval apart, after the launcher was
    proven gone. A proof newer than the last ``supervisor_stop_uncertain``
    event also lifts that fence.

Keep this module out of the protocol shape sources: it writes only registry
events, never controller-to-runtime payloads.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path

BOUND_KINDS = frozenset({"wordpress-exec"})
BOUND = "exec_container_bound"
REMOVED = "exec_container_removed"
FENCE = "supervisor_stop_uncertain"
CLEANUP_REASON = "exec_container_cleanup_unverified"
RECONCILED_REASON = "exec_container_reconciled"
RECEIPT_NAME = "exec-container.json"
RECEIPT_MAX_BYTES = 4096
REFUSAL = "owned work cessation is uncertain; retain job authority"
SETTLE_SECONDS = 2.0
_ACTIVE = ("running", "cancelling")


def container_name(job_id: str) -> str:
    """The one container name a WordPress exec job may create."""
    from .models import validate_job_id
    return "sandbox-exec-" + validate_job_id(job_id)


def write_receipt(path, record: dict) -> None:
    """Atomically record the container's state for the job's supervisor."""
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
    """The child's receipt: None if absent; unreadable or malformed reads unverified."""
    try:
        raw = Path(path).read_bytes()
    except FileNotFoundError:
        return None
    except OSError:
        return {"state": "unreadable"}
    try:
        record = json.loads(raw) if len(raw) <= RECEIPT_MAX_BYTES else None
    except ValueError:
        record = None
    if not isinstance(record, dict) or record.get("schema") != 1:
        return {"state": "malformed"}
    return record


def _last(connection, job_id: str, kind: str):
    row = connection.execute(
        "SELECT sequence, payload_json FROM job_events WHERE job_id=? AND kind=? "
        "ORDER BY sequence DESC LIMIT 1", (job_id, kind)).fetchone()
    if row is None:
        return None
    try:
        payload = json.loads(row[1])
    except (TypeError, ValueError):
        payload = {}
    return int(row[0]), payload if isinstance(payload, dict) else {}


def authority_refusal(connection, job_id: str) -> str | None:
    """Why this job may not become terminal or release a lease, or None.

    Runs inside the registry's own transaction. A stop fence holds until a
    newer removal proof; a bound container holds until any removal proof.
    """
    fence = _last(connection, job_id, FENCE)
    removed = _last(connection, job_id, REMOVED)
    if fence is not None and (removed is None or removed[0] < fence[0]):
        return REFUSAL
    if removed is None and _last(connection, job_id, BOUND) is not None:
        return REFUSAL
    return None


def bound_container(repository, job_id: str) -> str | None:
    with repository.transaction() as connection:
        bound = _last(connection, job_id, BOUND)
    name = (bound[1].get("container") if bound else None)
    return name if isinstance(name, str) and name == container_name(job_id) else None


def bind(repository, job_id: str) -> str:
    """Record the container binding before the child that creates it starts."""
    name = container_name(job_id)
    if bound_container(repository, job_id) is None:
        repository.append_event(job_id, BOUND, {"container": name})
    return name


def record_proof(repository, job_id: str, proof: dict) -> None:
    repository.append_event(job_id, REMOVED, proof)


def receipt_proof(receipt: dict | None, name: str) -> dict | None:
    """The proof a child receipt gives for this exact container, or None."""
    if (isinstance(receipt, dict) and receipt.get("removed_verified") is True
            and receipt.get("container") == name
            and receipt.get("state") in {"removed", "not_started"}):
        return {"container": name, "removed_verified": True, "source": "receipt",
                "state": receipt["state"]}
    return None


def prove_absent(name: str, *, remover=None, settle: float = SETTLE_SECONDS) -> dict:
    """Remove the named container and prove it absent twice, ``settle`` apart.

    Call only after the launcher is gone: the second check catches a create
    the dead docker client had already sent. Any failure (no Docker, a
    remote-only controller, rm refused) is an unverified result, never an
    exception, so callers keep the fence.
    """
    if remover is None:
        from sandbox.core import remove_exec_container as remover
    checks = []
    for attempt in range(2):
        try:
            result = dict(remover(name))
        except (Exception, SystemExit) as exc:  # noqa: BLE001 - proof failure, not a crash
            result = {"container": name, "removed_verified": False,
                      "detail": f"{type(exc).__name__}: {str(exc)[:200]}"}
        checks.append(result)
        if result.get("removed_verified") is not True:
            return {"container": name, "removed_verified": False, "source": "docker",
                    "checks": checks}
        if attempt == 0 and settle > 0:
            time.sleep(settle)
    return {"container": name, "removed_verified": True, "source": "docker", "checks": checks}


def launcher_gone(process: dict) -> bool:
    """True only when the recorded supervisor, child and child group are gone.

    A reused PID or an unrecorded child keeps the answer False: the fence
    stays rather than trusting a guess.
    """
    from .process import process_absence_proven
    pids = [process.get("supervisor_pid"), process.get("child_pid")]
    pgid = process.get("child_pgid")
    if any(type(pid) is not int or pid <= 1 for pid in pids) or type(pgid) is not int or pgid <= 1:
        return False
    for _ in range(2):
        if not all(process_absence_proven(pid) for pid in pids):
            return False
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            pass
        except OSError:
            return False
        else:
            return False
    return True


def mark_unverified(repository, job_id: str, detail: dict, *, exit_code=None) -> None:
    """Fence the job and record why, without ending it.

    The registry refuses a terminal state behind the fence and the lease
    reaper frees only terminal jobs, so the lease stays held.
    """
    from .models import Health, Lifecycle
    with repository.transaction() as connection:
        fence = _last(connection, job_id, FENCE)
        removed = _last(connection, job_id, REMOVED)
    fenced = fence is not None and (removed is None or removed[0] < fence[0])
    if not fenced:
        repository.append_event(job_id, FENCE, {
            "owned_work_stopped": False, "stop_error": None,
            "termination_reason": CLEANUP_REASON, **detail})
    repository.set_health(job_id, Health.ORPHANED, {"termination_reason": CLEANUP_REASON, **detail})
    current = repository.get(job_id)["lifecycle"]
    if current == Lifecycle.RUNNING.value:
        fields = {} if exit_code is None else {"exit_code": exit_code}
        repository.transition(job_id, Lifecycle.CANCELLING, termination_reason=CLEANUP_REASON,
            result_json=json.dumps(detail, sort_keys=True), **fields)
    elif current == Lifecycle.CANCELLING.value:
        # An already-cancelling job keeps its lifecycle; record why it stays.
        with repository.transaction(immediate=True) as connection:
            connection.execute(
                "UPDATE jobs SET termination_reason=? WHERE job_id=? AND lifecycle='cancelling'",
                (CLEANUP_REASON, job_id))


def _plan(repository, job_id: str) -> tuple[dict | None, str | None]:
    snapshot = repository.snapshot(job_id)
    if snapshot.get("kind") not in BOUND_KINDS:
        return None, "the job is not a WordPress exec job"
    name = bound_container(repository, job_id)
    if name is None:
        return None, "the job recorded no container binding"
    process = snapshot.get("process") or {}
    with repository.transaction() as connection:
        fenced = authority_refusal(connection, job_id) is not None
    plan = {"job_id": job_id, "kind": snapshot["kind"], "lifecycle": snapshot["lifecycle"],
            "container": name, "fenced": fenced,
            "process": {key: process.get(key) for key in (
                "host_boot_id", "supervisor_pid", "supervisor_start_identity",
                "child_pid", "child_pgid", "child_start_identity")}}
    if snapshot["lifecycle"] not in _ACTIVE:
        return plan, None if not fenced else "the job is terminal but still fenced"
    if not launcher_gone(process):
        return plan, "the job's supervisor or command is still running; wait or cancel it"
    return plan, None


def digest(plan: dict) -> str:
    return "sha256:" + hashlib.sha256(json.dumps(
        plan, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def settle(repository, job_id: str, *, scheduler=None, remover=None,
           settle_seconds: float = SETTLE_SECONDS) -> dict:
    """Prove a launcher-less job's container gone, then end it and free its lease.

    Unproven: the job is fenced with the reason recorded and keeps its lease.
    """
    from .models import Lifecycle
    plan, problem = _plan(repository, job_id)
    if plan is None or problem is not None:
        return {"ok": False, "job_id": job_id, "status": "refused", "reason": problem}
    if plan["lifecycle"] not in _ACTIVE:
        return {"ok": True, "job_id": job_id, "status": "already_settled"}
    proof = prove_absent(plan["container"], remover=remover, settle=settle_seconds)
    if proof["removed_verified"] is not True:
        mark_unverified(repository, job_id, {"container": plan["container"],
                                             "checks": proof["checks"]})
        return {"ok": False, "job_id": job_id, "status": "unverified",
                "container": plan["container"], "checks": proof["checks"]}
    record_proof(repository, job_id, proof)
    repository.transition(job_id, Lifecycle.INTERRUPTED, termination_reason=RECONCILED_REASON,
        output_completeness="partial", expected_lifecycles=frozenset(_ACTIVE),
        result_json=json.dumps({"reconciled": True, "owned_work_stopped": True,
                                "container": plan["container"]}, sort_keys=True))
    if scheduler is not None:
        scheduler.release(job_id)
    else:
        repository.release_leases(job_id)
    return {"ok": True, "job_id": job_id, "status": "released", "container": plan["container"]}


def reconcile_active(repository, *, scheduler=None, remover=None) -> list[str]:
    """Settle every active WordPress exec job whose launcher is gone.

    Run by startup reconciliation; cheap when nothing is orphaned, because
    Docker is asked only after the launcher is proven gone.
    """
    with repository.transaction() as connection:
        rows = connection.execute(
            "SELECT job_id FROM jobs WHERE kind IN ({}) AND lifecycle IN (?,?)".format(
                ",".join("?" * len(BOUND_KINDS))), (*sorted(BOUND_KINDS), *_ACTIVE)).fetchall()
    released = []
    for (job_id,) in rows:
        snapshot = repository.snapshot(job_id)
        if not launcher_gone(snapshot.get("process") or {}):
            continue
        try:
            result = settle(repository, job_id, scheduler=scheduler, remover=remover)
        except ValueError:
            continue
        if result.get("status") == "released":
            released.append(job_id)
    return released


def recovery(repository, job_id: str, *, confirm: bool = False,
             expected_plan: str | None = None, remover=None) -> dict:
    """``sb job-reconcile --job-id`` for a WordPress exec job: plan, then confirm."""
    plan, problem = _plan(repository, job_id)
    if plan is None:
        return {"ok": False, "job_id": job_id, "status": "refused", "reason": problem}
    plan_digest = digest(plan)
    result = {"ok": problem is None, "job_id": job_id, "container": plan["container"],
              "plan_digest": plan_digest, "lifecycle": plan["lifecycle"], "fenced": plan["fenced"],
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
    outcome = settle(repository, job_id, remover=remover)
    if outcome.get("status") == "released":
        from sandbox.application.workspace_service import finalize_terminal_workspace
        try:
            finalize_terminal_workspace(repository, job_id, None)
        except Exception:  # noqa: BLE001 - the result is already durable
            pass
    return {**result, **outcome, "requires_confirm": False}
