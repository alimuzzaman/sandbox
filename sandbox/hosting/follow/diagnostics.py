"""Bounded failure evidence from a follow's own retained jobs."""
from __future__ import annotations

import re
import shlex
from contextlib import contextmanager
from pathlib import Path

from sandbox.application.job_wait import page_text
from sandbox.services.redaction import redact_text

TAIL_BYTES = 8192
_CODE = re.compile(r"^[a-z][a-z0-9_]+$")
_HEALTH_TIMEOUT = re.compile(r"remote healthcheck did not return \d{3}-\d{3} within \d+ seconds")
_TYPESCRIPT = re.compile(r"\berror TS\d+:")
_APPLY_WENT_ON = "follow_apply_wait_deadline"


def explain(reason: str | None, *, apply_job_id: str | None, log: str) -> dict:
    """Classify only what the attempt or its log actually says."""
    token = (reason or "").partition(":")[0]
    code = token if _CODE.fullmatch(token) else "follow_attempt_failed"
    phase = "attempt"
    step = "Read the attempt job output before building these commits again."
    if apply_job_id:
        phase = "apply"
        step = "Inspect the original delivery and its job output before retrying."
        if code == _APPLY_WENT_ON:
            step = "Check the original apply job. It may have continued after the follow stopped waiting."
        elif "hosting_delivery_failed: blue_green_side_unhealthy:" in log:
            code = "blue_green_side_unhealthy"
            step = "Check the candidate's configured health endpoint and startup logs. Inspect the original delivery before retrying."
        elif _HEALTH_TIMEOUT.search(log):
            code = "stack_healthcheck_timeout"
            step = "Check the configured health path, HTTP response and startup logs. Inspect the original delivery before retrying."
    elif code.startswith("follow_prepare_"):
        phase = "prepare"
        step = "Fix the prepare command or its inputs, then push the fix."
        if _TYPESCRIPT.search(log):
            code = "follow_prepare_typescript_failed"
            step = "Fix the TypeScript errors in the followed repositories and push compatible commits."
    elif code == "submission_refused":
        phase = "submission"
        step = "Resolve the submission refusal before requesting another attempt."
    return {"code": code, "phase": phase, "next_step": step}


@contextmanager
def job_reader(runtime_dir: Path):
    """Open the owner's existing job ledger once, without initializing runtime state."""
    from sandbox.application.job_service import JobService
    from sandbox.jobs.registry import JobRepository
    from sandbox.jobs.storage import JobStorage

    try:
        storage = JobStorage.open_existing(runtime_dir)
        repository = JobRepository.open_existing(storage.root / "registry.sqlite3", busy_timeout_ms=250)
    except Exception:  # Missing, older, or busy job state must not hide the follow record.
        yield lambda *_: {}
        return
    try:
        service = JobService(repository, storage, components=None)
        yield lambda job_id, parent_id, request_id: _read_job(service, job_id, parent_id, request_id)
    finally:
        repository.close()


def _read_job(service, job_id: str, parent_id: str | None, request_id: str | None) -> dict:
    from sandbox.jobs import digest
    from sandbox.jobs.models import OutputQuery

    try:
        job = service.repository.get(job_id)
    except Exception:  # A pruned or unavailable job cannot contribute evidence.
        return {}
    if (job.get("parent_job_id"), job.get("request_id")) != (parent_id, request_id):
        return {}
    view = {key: job.get(key) for key in ("lifecycle", "exit_code", "request_id")}
    summary = digest.attach(job, service).get(digest.FIELD) or ""
    # The longer view of an apply error can include a nested code or endpoint failure
    # that the digest clipped. Prepare jobs usually have compiler errors in the digest.
    tail = ""
    if parent_id or not summary:
        try:
            query = OutputQuery(tail_bytes=TAIL_BYTES, max_bytes=TAIL_BYTES)
            tail = page_text(service.read_output(job_id, query)) or ""
        except Exception:  # Retention can expire between the ledger and log reads.
            pass
    if not summary and tail:
        data = tail.encode("utf-8")
        summary = digest.make([(data, len(data))], failed=True)
        if not summary:
            summary = "\n".join(tail.splitlines()[-4:])
    view["log_excerpt"] = redact_text(summary)[:3500]
    view["detail"] = redact_text(f"{summary}\n{tail}")
    return view


def failed_attempt(attempt: dict | None) -> bool:
    return bool(attempt and attempt.get("status") in {"failed", "unknown"})


def project(name: str, attempt: dict, read_job) -> dict:
    from sandbox.application.server_cli import nested_request_id
    from sandbox.hosting.follow.apply import apply_request_id

    attempt_job, apply_job = attempt.get("job_id"), attempt.get("apply_job_id")
    job_id = apply_job or attempt_job
    request_id = attempt.get("request_id")
    if apply_job and attempt_job and attempt.get("id"):
        request_id = nested_request_id(attempt_job, apply_request_id(name, attempt["id"]))
    elif apply_job:
        request_id = None
    job = read_job(job_id, attempt_job if apply_job else None, request_id) if job_id and request_id else {}
    diagnostic = explain(attempt.get("reason"), apply_job_id=apply_job, log=job.get("detail", ""))
    return {**diagnostic, "attempt_job_id": attempt_job, "apply_job_id": apply_job,
            "job_id": job_id, "job_lifecycle": job.get("lifecycle"), "job_exit_code": job.get("exit_code"),
            "delivery_request_id": job.get("request_id") if apply_job else None,
            "error": attempt.get("error"),
            "log_excerpt": job.get("log_excerpt") or None,
            "log_evidence": "available" if job.get("log_excerpt") else ("unavailable" if job_id else "no_job")}


def add_commands(follow: dict, remote: str | None) -> None:
    """Address commands to the controller's selected registration, or the local owner."""
    failure = follow.get("failure")
    if not failure:
        return
    job_id = failure.get("job_id")
    failure["next_cmd"] = (follow.get("attempt") or {}).get("next_command")
    if not job_id:
        return
    where = ["--remote", remote] if remote else ["--local"]
    failure["log_cmd"] = shlex.join(["sb", "job-output", job_id, *where, "--tail-bytes", str(TAIL_BYTES)])
    if failure["next_cmd"]:
        return
    request_id = failure.get("delivery_request_id")
    if failure.get("code") == _APPLY_WENT_ON or (follow.get("attempt") or {}).get("status") == "unknown":
        failure["next_cmd"] = shlex.join(["sb", "job-status", job_id, *where, "--json"])
    elif remote and request_id:
        failure["next_cmd"] = shlex.join(["sb", "delivery", "inspect", "--server-owned", *where,
                                         "--original-job-id", job_id, "--request-id", request_id, "--json"])
    else:
        failure["next_cmd"] = failure["log_cmd"]
