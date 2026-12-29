"""Settle a job whose supervisor could not prove that its command stopped.

Such a supervisor records ``supervisor_stop_uncertain``, leaves the job
``cancelling`` with its slot, workspace lease and instance lock, and exits.
That event fences every later transition and lease release, so without this
step the job held its slot for good. ``JobService.reconcile_startup`` calls
``settle_uncertain_stop`` once the supervisor itself is proven lost: when
nothing recorded for the job still runs (``process.recorded_work_ceased``), it
appends ``supervisor_stop_resolved`` with the proof, which lifts the fence, and
ends the job. Anything unproven keeps the fence, and the next reconcile asks
again.

Kept outside sandbox/application/job_service.py and registry.py, whose payload
shapes are protocol-fingerprinted (sandbox/remote_runtime/shapes.py): this
reads and writes only local registry rows.
"""
from __future__ import annotations

import json
from contextlib import nullcontext

from .exec_reaper import BOUND_KINDS
from .models import Lifecycle
from .process import recorded_work_ceased

UNCERTAIN = "supervisor_stop_uncertain"
RESOLVED = "supervisor_stop_resolved"


def uncertain_stops(connection, job_id: str) -> list[dict]:
    """Payloads of the job's uncertain stops that no later proof resolved."""
    rows = connection.execute(
        "SELECT payload_json FROM job_events WHERE job_id=? AND kind=? AND sequence > COALESCE("
        "(SELECT MAX(sequence) FROM job_events WHERE job_id=? AND kind=?), -1) ORDER BY sequence",
        (job_id, UNCERTAIN, job_id, RESOLVED)).fetchall()
    stops = [json.loads(row[0]) for row in rows]
    # A payload that redaction replaced whole still fences, with nothing known.
    return [stop if isinstance(stop, dict) else {} for stop in stops]


def settle_uncertain_stop(repository, job_id: str, process: dict, *, ending=None) -> bool | None:
    """End a job with an uncertain stop once its work is proven gone.

    ``None``: the job has no uncertain stop. ``False``: it stays fenced.
    ``True``: it is now ``interrupted`` and its leases may be released. The
    result never claims ``owned_work_stopped``: this proves that the recorded
    processes ended, not the supervisor's fuller check that a target lease
    takeover relies on. ``ending``, a context manager, is entered once the
    proof holds, while the job still owns its workspace; when it yields False
    the job stays fenced.
    """
    stops = uncertain_stops(repository.connection, job_id)
    if not stops:
        return None
    descendants: list = []
    for stop in stops:
        recorded = stop.get("owned_descendants")
        # Not a list: unknown descendants, which only a reboot can prove gone.
        descendants.extend(recorded if isinstance(recorded, list) else [None])
    proof = recorded_work_ceased(process, descendants)
    if proof is None:
        return False
    row = repository.get(job_id)
    if row["kind"] in BOUND_KINDS and not proof.get("boot_changed"):
        # Its container can outlive every process recorded here, and ending the
        # job frees the instance that container may still be writing to.
        return False
    with nullcontext(True) if ending is None else ending as may_end:
        if not may_end:
            return False
        repository.append_event(job_id, RESOLVED, proof)
        try:
            repository.transition(
                job_id, Lifecycle.INTERRUPTED,
                termination_reason=row.get("termination_reason") or "supervisor_lost",
                output_completeness="partial",
                result_json=json.dumps({**stops[-1], "reconciled": True,
                                        "evidence": "recorded processes are proven gone",
                                        "cessation": proof}, sort_keys=True))
        except ValueError:
            return False  # another reconcile ended it first
    return True
