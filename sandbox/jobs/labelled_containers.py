"""Remove the containers a job asked Sandbox to end with it.

``docker run`` starts a container under the Docker daemon, outside the job's
process tree, so a cancel or a deadline stops the client and not the container.
A command that starts one names its own job in a label:

    docker run --rm --label "sandbox.job.cleanup=$SANDBOX_DURABLE_JOB_ID" IMAGE ...

The job ID is random and unique, so that label is the proof the container
belongs to the job. A container without it is never touched or guessed at.
The job's supervisor removes them when the job has ended; ``sb job-reconcile``
removes the ones a lost supervisor left.
"""
from __future__ import annotations

LABEL = "sandbox.job.cleanup"


def _outcome(removal: dict | None = None, error: str | None = None) -> dict:
    return {"removed": [], "failed": [], **(removal or {}), "error": error}


def _listed(label_filter: str) -> list[tuple[str, str]] | None:
    """(container ID, job ID) of each labelled container; None without an answer."""
    from sandbox import core
    listed = core.exec_docker("ps", "-a", "--no-trunc", "--filter", f"label={label_filter}",
                              "--format", '{{.ID}}\t{{.Label "%s"}}' % LABEL)
    if listed is None or listed.returncode != 0 or listed.termination_reason is not None:
        return None
    rows = [line.split("\t") for line in (listed.stdout or "").splitlines()]
    return [(row[0], row[1].strip()) for row in rows if len(row) == 2]


def remove_for_job(job_id: str) -> dict:
    """Remove the containers labelled for one job that has ended. Never raises."""
    from sandbox import core
    try:
        listed = _listed(f"{LABEL}={job_id}")
        if listed is None:
            return _outcome(error="Docker did not answer")
        owned = [container for container, owner in listed if owner == job_id]
        return _outcome(core.exec_remove_containers(owned) if owned else None)
    except (Exception, SystemExit) as exc:  # noqa: BLE001 - cleanup never fails the job
        # SystemExit: a remote-only controller refuses local engine calls.
        return _outcome(error=str(exc)[:200] or type(exc).__name__)


def remove_for_ended_jobs(repository) -> dict:
    """Remove labelled containers of this registry's ended jobs. Never raises.

    A job this registry does not know may belong to another one: kept.
    """
    from sandbox import core
    from .exec_reaper import _TERMINAL, _lifecycles
    try:
        listed = _listed(LABEL)
        if listed is None:
            return _outcome(error="Docker did not answer")
        if not listed:
            return _outcome()
        lifecycles = _lifecycles(repository, {owner for _container, owner in listed})
        ended = [container for container, owner in listed if lifecycles.get(owner) in _TERMINAL]
        return _outcome(core.exec_remove_containers(ended) if ended else None)
    except (Exception, SystemExit) as exc:  # noqa: BLE001 - the next reconcile retries
        return _outcome(error=str(exc)[:200] or type(exc).__name__)
