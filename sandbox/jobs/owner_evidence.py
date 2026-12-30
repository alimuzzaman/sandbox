"""Private owner-runtime projection over one retained job.

The default delivery projection (``registry.read_delivery_job_evidence``) is a
protocol-fingerprinted control payload, so its bytes and shape stay unchanged.
Hosted baseline and owner admission additionally need the retained execution
deadline and a digest of the retained argv. Those are read here from a second
bounded snapshot, bound to the first by the immutable ``request_digest``, and
merged into a copy of the default projection. Neither field leaves the owner
process: argv is hashed in place and never exported.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
import sqlite3
import time

from . import registry
from ._trace_snapshot import SnapshotBudget, SnapshotMissing, read_connection


def read_owner_job_evidence(path, job_id: str, *, include_deadline: bool = False,
                            include_invocation: bool = False) -> dict:
    """Default delivery evidence plus the opted-in private owner fields."""
    result = registry.read_delivery_job_evidence(path, job_id)
    if not (include_deadline or include_invocation) or result.get("job") is None:
        return result
    unavailable = {**result, "state": "partial", "reason": "job_evidence_unavailable"}
    job = dict(result["job"])
    submitted = dict(result["submitted"]) if result.get("submitted") else None
    budget = SnapshotBudget()
    connection = None
    try:
        connection = read_connection(path, budget=budget, rows=(("jobs", "job_id", job_id),))
        connection.execute("BEGIN")
        row = connection.execute(
            "SELECT request_digest, deadline_seconds, "
            "CASE WHEN json_valid(submission_json) AND length(submission_json)<=65536 "
            "THEN json_extract(submission_json, '$.deadline_seconds') END, "
            "CASE WHEN json_valid(submission_json) AND length(submission_json)<=65536 "
            "AND json_type(submission_json, '$.argv')='array' "
            "THEN json_extract(submission_json, '$.argv') END "
            "FROM jobs WHERE job_id=? LIMIT 1", (job_id,)).fetchone()
        budget.check()
        # Both snapshots must describe the same immutable submission.
        if row is None or row[0] != job.get("request_digest"):
            return unavailable
        if include_deadline:
            if type(row[1]) is not int or row[1] <= 0:
                return {**result, "state": "partial", "reason": "job_evidence_invalid"}
            job["deadline_seconds"] = row[1]
            if submitted is not None:
                submitted["deadline_seconds"] = row[2]
        if include_invocation:
            if submitted is None or not isinstance(row[3], str):
                return {**result, "state": "partial", "reason": "job_invocation_unavailable"}
            argv = json.loads(row[3])
            if (type(argv) is not list or not 1 <= len(argv) <= 256
                    or any(type(value) is not str or "\x00" in value for value in argv)
                    or not argv[0] or sum(len(value.encode("utf-8")) for value in argv) > 65536):
                return {**result, "state": "partial", "reason": "job_invocation_unavailable"}
            submitted["invocation_digest"] = "sha256:" + hashlib.sha256(json.dumps(
                argv, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")).hexdigest()
        budget.check()
        return {**result, "job": job, "submitted": submitted}
    except SnapshotMissing:
        return unavailable
    except (sqlite3.Error, OSError, ValueError, RecursionError):
        return unavailable
    finally:
        if connection is not None:
            connection.close()


def current_job_remaining_seconds(path) -> int | None:
    """Whole seconds left of the durable job this process runs in, else None.

    A budget for a child step, never an authority: the job id comes from the
    environment, and an unreadable or finished job answers None.
    """
    job_id = os.environ.get("SANDBOX_DURABLE_JOB_ID")
    if not job_id:
        return None
    for attempt in range(5):
        if attempt:
            time.sleep(0.05)
        evidence = read_owner_job_evidence(path, job_id, include_deadline=True)
        # A concurrent registry write makes one snapshot unreadable, not the job.
        if evidence.get("reason") != "job_evidence_unavailable":
            break
    job = evidence.get("job") or {}
    duration = job.get("deadline_seconds")
    if job.get("lifecycle") != "running" or type(duration) is not int:
        return None
    try:
        started = datetime.fromisoformat(job["started_at"].replace("Z", "+00:00"))
        elapsed = (datetime.now(timezone.utc) - started).total_seconds()
    except (KeyError, TypeError, ValueError, AttributeError):
        return None
    return max(0, int(duration - max(0.0, elapsed)))
