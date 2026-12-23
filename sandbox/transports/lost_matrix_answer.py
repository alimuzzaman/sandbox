"""What to say when a remote accepted a job matrix but its answer was lost.

This runs on the controller only. It reads the jobs with the ``job-list`` the
transport already has, so nothing sent to or returned by the runtime changes.
"""
from __future__ import annotations


def accepted_matrix_jobs(transport, submissions: list) -> list[dict]:
    """The accepted jobs of a matrix, matched by their own request ids.

    One read. An empty list proves nothing: the remote may still be accepting
    them, or may not have answered this read either.
    """
    first = submissions[0]
    wanted = {item.request_id for item in submissions if item.request_id}
    if not wanted:
        return []
    try:
        rows = transport.list(first.remote_name, limit=200,
                              project_identity=first.project_identity)["jobs"]
    except Exception:  # noqa: BLE001 - the lost answer is reported either way
        return []
    return [{key: row.get(key) for key in ("job_id", "request_id", "workspace_label", "lifecycle")}
            for row in rows if row.get("request_id") in wanted and isinstance(row.get("job_id"), str)]


def describe(transport, submissions: list, unknown: dict,
             otherwise: str = "remote matrix acceptance response is unavailable") -> tuple[str, dict]:
    """The message and detail of the error for a lost matrix answer.

    ``otherwise`` is the message when the remote names no accepted job.
    """
    found = accepted_matrix_jobs(transport, submissions)
    if not found:
        return otherwise, unknown
    message = (f"the remote accepted {len(found)} of {len(submissions)} jobs, but its answer "
               "was lost; do not submit again. Jobs: "
               + ", ".join(item["job_id"] for item in found[:8])
               + (" and more" if len(found) > 8 else "")
               + f". List them with: sb job-list --remote {submissions[0].remote_name}")
    return message, {**unknown, "accepted_jobs": found[:32]}
