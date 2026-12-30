"""Find the job of a remote submission whose answer was lost or did not match.

This runs on the controller only. It sends the ``job-list`` and ``job-status``
reads every supported runtime already serves, so nothing sent to or returned by
the runtime changes. It never submits. A request without an id cannot be found
again: the id is part of what was submitted, so none can be added afterwards.
"""
from __future__ import annotations

import copy
import json
import re
import shlex
import time

LOOKUP_SECONDS = 20
LOOKUP_ROWS = 200


def pinned(transport, remote: dict):
    """The same transport, bound to the registration the submission used.

    The alias may name another server by now, so it is not resolved again.
    """
    view = copy.copy(transport)
    view.remote_lookup = lambda _name: remote
    return view


def is_refusal(payload: dict | None, exit_code: int) -> bool:
    """Whether the server answered with a refusal, so that no answer was lost.

    A refusal says why. After ssh's own 255 the answer may be cut short.
    """
    if exit_code == 255 or not payload or payload.get("ok") is not False:
        return False
    error = payload.get("error")
    reasons = [payload.get("code"), error]
    if isinstance(error, dict):
        reasons += [error.get("code"), error.get("message")]
    return any(isinstance(reason, str) and reason.strip() for reason in reasons)


def lookup_command(submission) -> str:
    """The command that lists this project's jobs on the submission's remote."""
    identity = submission.project_identity
    known = isinstance(identity, str) and re.fullmatch(r"(?:project:)?[a-f0-9]{64}", identity)
    command = shlex.join(["sb", "job-list", "--remote", submission.remote_name,
                          *(["--project-identity", identity] if known else []),
                          "--limit", str(LOOKUP_ROWS), "--json"])
    return command + (f"  # find request_id={submission.request_id}" if submission.request_id else "")


def retained_submission(submission, argv: list[str], source: dict, workspace_path: str,
                        source_root: str | None, output_profile_definition: dict):
    """The submission as the server's ``job-start`` builds it from what was sent.

    Its canonical digest is the retained ``request_digest``. It covers every
    field, so also the retry lineage and the project root.
    ``output_profile_definition`` is the server's own: only the name is sent, and
    no read of a protocol 41 runtime returns it.
    """
    from sandbox.jobs.models import JobSubmission, SourceIdentity
    return JobSubmission(
        kind=submission.kind, project_root=workspace_path,
        project_identity=submission.project_identity, target_kind="local",
        workspace_label=submission.workspace_label, argv=tuple(argv),
        deadline_seconds=submission.deadline_seconds,
        source=SourceIdentity(source["identity"], source["commit"], source["dirty_digest"],
                              source.get("content_digest")),  # None without a checkout
        request_id=submission.request_id, cwd_relative=submission.cwd_relative,
        execution_profile=submission.execution_profile, output_profile=submission.output_profile,
        output_profile_definition=output_profile_definition,
        deadline_source=submission.deadline_source, deadline_reminder=submission.deadline_reminder,
        stall_seconds=submission.stall_seconds,
        cancel_grace_seconds=submission.cancel_grace_seconds,
        cancel_on_stall=submission.cancel_on_stall, cleanup_policy=submission.cleanup_policy,
        execution_policy_provenance=dict(submission.execution_policy_provenance or {}),
        materialization_source_root=source_root)


def _listed(row: dict, submission, source: dict) -> bool:
    """Whether a ledger row agrees with the submission in all ``job-list`` shows."""
    sent = (("kind", submission.kind), ("target_kind", "local"), ("remote_name", None),
            ("parent_job_id", None), ("sync_relationship_id", None), ("sync_generation_id", None),
            ("project_identity", submission.project_identity),
            ("workspace_label", submission.workspace_label), ("workspace_mode", "persistent"),
            ("execution_profile", submission.execution_profile),
            ("output_profile", submission.output_profile),
            ("deadline_seconds", submission.deadline_seconds),
            ("deadline_source", submission.deadline_source),
            ("source_identity", source["identity"]), ("source_commit", source["commit"]),
            ("source_dirty_digest", source["dirty_digest"]))
    return all(key in row and row[key] == value for key, value in sent)


def _receipt(state: dict, submission, argv: list[str], source: dict, workspace_path: str,
             source_root: str | None) -> dict | None:
    """The receipt of a retained job, or None unless it has all that was sent.

    The output profile definition is taken from the job itself, so this alone does
    not tell this submission from an earlier one with the same request id.
    """
    from sandbox.application.job_service import JobService
    from sandbox.jobs.acceptance import require_retained_acceptance
    from sandbox.transports.remote_jobs import _require_submission_ack
    try:
        # A retry keeps the command, source and policy of the job it repeats.
        if (state["retry_of_job_id"] is not None or state["attempt"] != 1
                or state["project_root"] != workspace_path
                or not _listed(state, submission, source)):
            return None
        expected = retained_submission(submission, argv, source, workspace_path, source_root,
                                       state["submission"]["output_profile_definition"])
        if state["request_digest"] != expected.canonical_digest():
            return None
        receipt = JobService._accepted(state, replay=True)
        # The checks a direct answer has to pass.
        _require_submission_ack(receipt, expected_policy={
            "profile": submission.execution_profile,
            "deadline_seconds": submission.deadline_seconds,
            "deadline_source": submission.deadline_source,
            "deadline_reminder": submission.deadline_reminder,
            "stall_seconds": submission.stall_seconds,
            "cancel_grace_seconds": submission.cancel_grace_seconds,
            "cancel_on_stall": submission.cancel_on_stall,
            "cleanup_policy": submission.cleanup_policy,
            "provenance": dict(submission.execution_policy_provenance or {}),
        })
        require_retained_acceptance(receipt, request_id=submission.request_id, source=source)
    except (AttributeError, KeyError, RuntimeError, TypeError, ValueError):
        return None
    return receipt


def _look_up(view, submission, argv: list[str], source: dict, workspace_path: str,
             source_root: str | None, own_id: bool) -> tuple[str, dict | None]:
    """``(what the ledger showed, receipt or recorded job)`` from one bounded lookup."""
    from sandbox.jobs.models import validate_ack_job_id
    from sandbox.transports.remote_jobs import _decode_job_page
    deadline = time.monotonic() + LOOKUP_SECONDS
    page = _decode_job_page(view.control(
        submission.remote_name,
        ["job-list", "--limit", str(LOOKUP_ROWS), "--project-identity", submission.project_identity],
        deadline=deadline))
    rows = [row for row in page["jobs"] if row.get("request_id") == submission.request_id]
    if len(rows) != 1:
        return ("ambiguous" if rows else "no_match"), None
    if not _listed(rows[0], submission, source):
        return "mismatch", None
    # The list shows neither digest nor lineage. ``job-status`` does, but like
    # any status read it may advance the server's queue, so only this row is read.
    job_id = validate_ack_job_id(rows[0].get("job_id"))
    state = view.control(submission.remote_name, ["job-status", job_id], deadline=deadline)
    receipt = (_receipt(state, submission, argv, source, workspace_path, source_root)
               if state.get("job_id") == job_id else None)
    if receipt is None:
        return "mismatch", None
    if not own_id:
        # An earlier submission may have used this id under another definition of
        # the output profile. The server then refused this one, and that was lost.
        return "unproven", {"recorded_job_id": job_id}
    # ``job-start`` commits the row as ``accepted`` first and launches after. Only
    # two things show that it could no longer fail: it queued the job, its last
    # step before it answers, or the supervisor it started recorded the start.
    if not state.get("queued_at"):
        if state.get("termination_reason") == "supervisor_launch_failed":
            # ``job-start`` launched the job itself and failed: that answer was an
            # error. After a queue it was a receipt, whatever a later launch did.
            return "launch_failed", {"recorded_job_id": job_id}
        if not state.get("started_at"):
            # Also a job cancelled or interrupted by now may have been refused.
            return "not_launched_yet", {"recorded_job_id": job_id}
    return "found", {**receipt, "receipt_recovered": True}


def recover(transport, remote: dict, submission, argv: list[str], source: dict,
            error: Exception, *, workspace_path: str, deployed: dict | None,
            refused: bool = False, own_id: bool = False) -> dict:
    """The original job's receipt, else raise ``error`` with how to look it up.

    ``refused``: the server gave a typed refusal, so no answer was lost.
    ``own_id``: this process made the random request id and submits it for the
    first time, so a job with that id can only come from this submission.
    ``detail.lookup`` says what the ledger showed: ``no_match``, ``ambiguous``,
    ``mismatch``, ``unproven`` (same request, but not provably this submission),
    ``launch_failed``, ``not_launched_yet`` (recorded, but the server may still
    fail to launch it), or ``failed`` when it could not be read.
    ``no_match`` proves nothing: the server may still be accepting the job.
    """
    # A server CLI job has its own admission deadline and its own recovery text.
    if submission.kind != "server-cli":
        extra = {"lookup_cmd": lookup_command(submission)}
        if submission.request_id and not refused:
            try:
                outcome, found = _look_up(
                    pinned(transport, remote), submission, argv, source, workspace_path,
                    None if deployed is None else deployed["target_path"], own_id)
            except Exception:  # noqa: BLE001 - the lost answer is reported either way
                outcome, found = "failed", None
            if outcome == "found":
                return found
            extra.update(found or {}, lookup=outcome)
        error.detail = {**(error.detail or {}), **extra}
    raise error from error.__cause__
