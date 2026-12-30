"""Bounded control-plane transport for jobs hosted on a provisioned remote."""

from __future__ import annotations

import json
import base64
import functools
import hashlib
import os
import random
import time
import inspect
import re
import shlex
import subprocess
from pathlib import PurePosixPath
from typing import Any, Callable

from sandbox.jobs.models import (normalize_output_page_bytes,
                                 normalize_output_wait_seconds, validate_ack_job_id)
from sandbox.services.redaction import (
    CredentialLikeArgv, redact_structure, redact_text, require_safe_argv)
from sandbox.transports.job_deploy import job_deploy_options, own_start_ref, run_with_input
from sandbox.workspaces import staged_source
from sandbox.workspaces.checkout import BUSY_CAUSES, TRANSIENT_BUSY_CAUSES
from sandbox.jobs.acceptance import CONTRACT as ACCEPTANCE_CONTRACT, deployed_source, require_retained_acceptance
from sandbox.services.source_fingerprint import source_has_changes

# The project config a Compose exec job was submitted with, relative to the project root.
EXEC_CONFIG_FILE_ENV = "SANDBOX_EXEC_CONFIG_FILE"


_CREDENTIAL_ARGV_REFUSAL = (
    "remote job command contains credential-like material and was refused. Keep real "
    "credentials out of argv and project files. For public helper source, save it under "
    "the project directory and pass its project-relative file path (for example, "
    "`python scripts/canary.py`); the submitted working tree is bound by its commit "
    "and dirty digest."
)


class RemoteJobTransportError(RuntimeError):
    """Bounded, retryable failure from a remote job control operation."""

    code = "remote_job_transport_error"
    retryable = True
    # The failed command's own typed ``code`` when its JSON carried a safe one.
    # Callers match it against a closed set; it is never shown verbatim.
    remote_code: str | None = None
    # Protocol 29: the refusal's optional ``reason`` and ``locator``, kept only
    # when shaped like a closed token and a short path. Callers validate both
    # against their own closed contract before showing either.
    remote_reason: str | None = None
    remote_locator: str | None = None
    # True when the call got no answer from the remote CLI at all (the runner
    # raised, or ssh itself exited 255): a read-only probe may retry it.
    connection_failed: bool = False
    # True when asking again cannot give another answer, so a wait need not
    # spend its whole limit on it.
    settled: bool = False

    def __init__(self, message: str = "", *, retryable: bool | None = None,
                 detail: dict | None = None) -> None:
        super().__init__(message)
        if retryable is not None:
            self.retryable = retryable
        self.detail = dict(detail) if isinstance(detail, dict) else None

    def to_payload(self, *, remote: str | None = None,
                   operation: str | None = None) -> dict:
        """Return a redacted envelope when a remote control call has no receipt."""
        allowed_operations = {
            "exec", "test", "job-output", "job-status", "job-list", "job-cancel",
            "job-retry", "job-cleanup", "job-artifacts", "job-artifact-get", "job-metrics",
        }
        operation = operation if operation in allowed_operations else "job"
        return {
            "ok": False,
            "status": "unknown",
            "code": self.code,
            "error": _safe_remote_detail(str(self)) or "remote job transport failed",
            "target": _admission_target({"kind": "remote", "remote": remote}),
            "operation": operation,
            "retryable": bool(self.retryable),
            "acceptance": "unknown" if operation in {"exec", "test"} else None,
            **({"detail": self.detail} if self.detail else {}),
        }


class RemoteSshTimeout(RemoteJobTransportError):
    """An SSH control call outlived its bound; the remote may still have acted."""

    code = "remote_ssh_timeout"
    retryable = True


class RemoteHomeTimeout(RemoteJobTransportError):
    """The remote Sandbox home could not be resolved in time; nothing ran there."""

    code = "remote_home_resolution_timeout"
    retryable = True


class RemoteNotRegistered(RemoteJobTransportError):
    """No provisioned registration has this name; nothing was asked."""

    settled = True


class RemoteJobRefused(RemoteJobTransportError):
    """The job was definitely not accepted, and the same request cannot work as it is."""

    code = "remote_job_refused"
    retryable = False
    # Read by the server CLI dispatch: this request was never submitted.
    server_cli_not_submitted = True
    server_cli_failed_step = "request"

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message, retryable=False)
        self.code = code

    def to_payload(self, *, remote: str | None = None,
                   operation: str | None = None) -> dict:
        payload = super().to_payload(remote=remote, operation=operation)
        payload.update(status="refused", acceptance="not_accepted")
        return payload


def _require_storable_argv(argv) -> None:
    """Refuse a command the server cannot record here, before anything is sent."""
    try:
        require_safe_argv(argv)
    except CredentialLikeArgv as exc:
        raise RemoteJobRefused(exc.error_code, _CREDENTIAL_ARGV_REFUSAL) from None
    _require_argv_size(argv)


def _require_plain_command(submission) -> None:
    """A job without a source has no checkout for any of these to refer to."""
    if (submission.kind != "exec" or submission.cwd_relative != "."
            or submission.sync_relationship_id is not None or submission.source.commit is not None):
        raise RemoteJobRefused(
            "no_source_conflict", "a job without a source takes only a plain command")


def _require_argv_size(argv) -> None:
    """Refuse an oversized command here instead of on the server, after an upload."""
    from sandbox.jobs.registry import JobSubmissionTooLarge, require_submission_argv_size
    try:
        require_submission_argv_size(argv)
    except JobSubmissionTooLarge as exc:
        raise RemoteJobRefused(exc.error_code, str(exc)) from None


class RemoteJobAlreadyTerminal(RemoteJobTransportError):
    """The controller answered that the job already finished: a final outcome."""

    code = "already_terminal"
    retryable = False


class RemoteJobSourceNotGitCheckout(RemoteJobTransportError):
    """The job source is not a git checkout; refused before any remote call."""

    code = "source_not_git_checkout"
    retryable = False


class RemoteJobSourcePushTimeout(RemoteJobTransportError):
    """The source push hit its limit; no job was accepted."""

    code = "remote_push_timeout"


class RemoteJobSourceCommitConflict(RemoteJobTransportError):
    """``--source-commit`` names a tree other than the one a deploy would upload."""

    code = "dirty_tree_conflicts_with_source_commit"
    retryable = False


class RemoteJobWorkspaceBusy(RemoteJobTransportError):
    """The remote workspace was busy before the job was accepted; nothing ran.

    ``busy_cause`` is the remote's finite cause when it reported one, and
    ``holder_job_id`` the job the remote's registry names as owner. Both are
    None for an older runtime that reports only the bare busy code.
    """

    code = "workspace_busy"
    retryable = True

    def __init__(self, message: str = "", *, busy_cause: str | None = None,
                 holder_job_id: str | None = None, detail: dict | None = None) -> None:
        super().__init__(message, retryable=True, detail=detail)
        self.busy_cause = busy_cause if busy_cause in BUSY_CAUSES else None
        self.holder_job_id = holder_job_id

    @property
    def transient(self) -> bool:
        """Whether the refusal proves a short pre-acceptance lock conflict."""
        return self.busy_cause in TRANSIENT_BUSY_CAUSES


def require_source_commit_matches_tree(project_root: str, commit: str | None) -> str | None:
    """Refuse an explicit source commit the working tree does not hold exactly.

    A deploy uploads the working tree as it is. Uploading tracked or untracked
    changes while the caller named one commit would run code that commit does
    not contain, so refuse before any remote call. Ignored files are not part
    of the deployed tree and do not count.

    Returns the full commit id the tree was checked against, or None when no
    check applied. The tree can still change before the deploy stages it, so
    the caller compares this id with the staged commit afterwards.
    """
    if not commit or not os.path.isdir(project_root):
        return None  # A missing directory is the deploy's refusal to make.
    from sandbox.core._remote import changed_files_text, current_files_command, git_environment

    def git(*argv: str) -> subprocess.CompletedProcess:
        return subprocess.run(["git", *argv], cwd=project_root, env=git_environment(),
                              capture_output=True, text=True, check=False, timeout=30)

    dirty = git("status", "--porcelain", "--untracked-files=normal")
    if dirty.returncode != 0:
        return None  # Not a checkout: the non-git refusal owns this case.
    if dirty.stdout.strip():
        raise RemoteJobSourceCommitConflict(
            "--source-commit was given but the working tree has uncommitted tracked or "
            f"untracked changes{changed_files_text(dirty.stdout)}; drop "
            "--source-commit to send the current files, or commit or remove them. "
            f"`{current_files_command()}` sends them without Git")
    head = git("rev-parse", "--verify", "--quiet", "HEAD^{commit}").stdout.strip()
    wanted = git("rev-parse", "--verify", "--quiet", f"{commit}^{{commit}}").stdout.strip()
    if not wanted or wanted != head:
        error = RemoteJobSourceCommitConflict(
            "--source-commit does not name the checked-out HEAD; check out that commit "
            "or drop --source-commit")
        error.code = "source_commit_not_checked_out"
        raise error
    return head


def _require_explicit_source_commit(submission) -> str | None:
    """Deploy-based submissions upload the tree; an explicit commit must match it."""
    if submission.sync_relationship_id is not None or submission.kind == "server-cli":
        return None
    return require_source_commit_matches_tree(submission.project_root, submission.source.commit)


def source_commit_changed_during_staging(pinned: str, staged: object) -> RemoteJobTransportError:
    """The refusal when the staged tree is not the commit checked before staging."""
    error = RemoteJobSourceCommitConflict(
        f"--source-commit {pinned[:12]} was checked out when the job was requested, but the "
        f"tree staged for upload is {str(staged or 'a dirty tree')[:12]}; HEAD moved or the "
        "tree changed during staging. Nothing was submitted; retry once the checkout is stable")
    error.code = "source_commit_changed_during_staging"
    return error


def remote_timeout_error(exc: BaseException) -> RemoteJobTransportError | None:
    """The typed transport error for a raw timeout raised below the transport.

    The expired command line can name private paths, so it is never echoed.
    """
    from sandbox.core._remote import RemoteHomeResolutionTimeout
    if isinstance(exc, RemoteHomeResolutionTimeout):
        return RemoteHomeTimeout(str(exc))
    if isinstance(exc, subprocess.TimeoutExpired):
        return RemoteSshTimeout(
            f"a remote SSH call timed out after {float(exc.timeout or 0):g} seconds; "
            "inspect remote state before retrying")
    return None


_SSH_CONNECT_TIMEOUT = re.compile(
    r"^(?:ssh: connect to host \S+ port \d+: (?:operation|connection) timed out"
    r"|connection timed out during banner exchange"
    r"|connection to \S+ port \d+ timed out)\s*$", re.IGNORECASE | re.MULTILINE)


def ssh_connect_timed_out(result: object) -> bool:
    """Recognize OpenSSH's own connection timeout, including its exit-255 form."""
    if getattr(result, "returncode", None) != 255 or getattr(result, "stdout", None):
        return False
    stderr = getattr(result, "stderr", "")
    if isinstance(stderr, bytes):
        stderr = stderr.decode("utf-8", "replace")
    return isinstance(stderr, str) and _SSH_CONNECT_TIMEOUT.search(stderr) is not None


class TailnetSshDenied(RemoteJobTransportError):
    """The joined remote's tailnet SSH policy refused the login; nothing ran there.

    Raised only after a bare ``true`` session was refused the same way (see
    sandbox/remote_runtime/tailnet_ssh.py). It says nothing about an earlier
    attempt that used the same request id.
    """

    code = "tailnet_ssh_denied"
    retryable = False
    settled = True


class TailnetSshCheckRequired(RemoteJobTransportError):
    """Tailscale check mode asked for re-authentication; whether a command ran is unknown."""

    code = "tailnet_ssh_check_required"
    retryable = False
    settled = True


_NETWORK_CAPACITY_CODES = frozenset({
    "docker_network_capacity_unavailable",
    "docker_network_subnet_exhausted",
    "network_allocation_conflict",
})
_SAFE_REMOTE_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_SAFE_ADMISSION_REASONS = frozenset({
    "ambiguous_pool_evidence",
    "inconsistent_capacity_totals",
    "inconsistent_pool_totals",
    "invalid_capacity_totals",
    "invalid_collision_evidence",
    "invalid_ownership_evidence",
    "invalid_pool_capacity",
    "invalid_pool_evidence",
    "invalid_range_evidence",
    "missing_pool_evidence",
    "network_allocation_conflict",
    "network_ipam_unavailable",
    "ownership_does_not_cover_allocations",
    "probe_failed",
    "probe_incomplete",
    "probe_not_successful",
    "probe_output_ambiguous",
    "probe_output_unavailable",
    "range_exhausted",
    "range_store_unavailable",
})
_SAFE_ADMISSION_ID = re.compile(r"^pool-[0-9a-f]{16,64}$")
_MAX_ADMISSION_INTEGER = 10**18
_MAX_ADMISSION_POOLS = 32


def _admission_int(value: object) -> int | None:
    """Keep bounded non-negative counters from an untrusted decision."""
    if (isinstance(value, int) and not isinstance(value, bool)
            and 0 <= value <= _MAX_ADMISSION_INTEGER):
        return value
    return None


def _admission_reason(value: object, fallback: str | None = None) -> str | None:
    if isinstance(value, str) and value in _SAFE_ADMISSION_REASONS:
        return value
    return fallback


def _admission_opaque_id(value: object) -> str | None:
    """Retain evaluator IDs, replacing malformed values with no identifier."""
    if isinstance(value, str) and _SAFE_ADMISSION_ID.fullmatch(value):
        return value
    return None


def _admission_capacity(value: object) -> dict:
    """Whitelist the bounded capacity fields exposed by the policy evaluator."""
    if not isinstance(value, dict):
        return {"status": "unavailable", "usable_subnets": None}
    status = value.get("status")
    result = {
        "status": status if isinstance(status, str) and status in {
            "complete", "partial", "unavailable",
        }
        else "unavailable",
    }
    for field in ("total_subnets", "allocated_subnets", "usable_subnets",
                  "required_subnets"):
        if field in value:
            result[field] = _admission_int(value.get(field))
    # Every blocked decision produced by the evaluator carries this field;
    # retaining a null fallback makes malformed decisions fail closed without
    # exposing their original shape.
    result.setdefault("usable_subnets", None)
    pools = value.get("pools")
    if isinstance(pools, list):
        safe_pools = []
        for item in pools[:_MAX_ADMISSION_POOLS]:
            if not isinstance(item, dict):
                continue
            pool_id = _admission_opaque_id(item.get("pool_id"))
            if pool_id is None:
                continue
            safe_pool = {"pool_id": pool_id}
            for field in ("capacity_subnets", "allocated_subnets", "usable_subnets"):
                if field in item:
                    safe_pool[field] = _admission_int(item.get(field))
            safe_pools.append(safe_pool)
        if safe_pools:
            result["pools"] = safe_pools
    return result


def _admission_evidence(value: object) -> dict:
    """Whitelist evidence summaries; never forward probe output or paths."""
    if not isinstance(value, dict):
        return {"status": "unavailable"}
    status = value.get("status")
    result = {
        "status": status if isinstance(status, str) and status in {
            "complete", "partial", "unavailable",
        }
        else "unavailable",
    }
    if value.get("inventory") == "address_pools_and_network_ipam":
        result["inventory"] = "address_pools_and_network_ipam"
    reason = _admission_reason(value.get("reason"))
    if reason is not None:
        result["reason"] = reason
    collision_count = _admission_int(value.get("collision_count"))
    if collision_count is not None:
        result["collision_count"] = collision_count
    ownership = value.get("ownership")
    if isinstance(ownership, dict):
        safe_ownership = {}
        for owner in ("sandbox", "foreign", "unattributed"):
            field = f"{owner}_allocated_subnets"
            if field in ownership:
                safe_ownership[field] = _admission_int(ownership.get(field))
        if safe_ownership:
            result["ownership"] = safe_ownership
    return result


def _admission_target(value: object) -> dict:
    """Expose only an opaque remote name; no SSH, path, or host metadata."""
    remote = (
        value.get("remote")
        if isinstance(value, dict) and value.get("kind") == "remote"
        else None
    )
    if not (isinstance(remote, str) and _SAFE_REMOTE_NAME.fullmatch(remote)):
        remote = None
    return {"kind": "remote", "remote": remote}


class RemoteJobAdmissionError(RemoteJobTransportError):
    """A bounded public refusal raised before remote staging can begin."""

    _ERROR = "remote job submission blocked by Docker network capacity admission"
    _GUIDANCE = (
        "Review the bounded Docker address-pool plan and scoped Sandbox "
        "ownership evidence before retrying."
    )

    def __init__(self, decision: object) -> None:
        # Keep the source decision private.  Callers must use to_payload(),
        # whose closed whitelist prevents exception data from crossing an API
        # boundary by way of str(), repr(), or an accidental dict merge.
        if not isinstance(decision, dict):
            decision = getattr(decision, "decision", None)
        self._decision = decision if isinstance(decision, dict) else {}
        super().__init__(self._ERROR)

    def to_payload(self, *, remote: str | None = None,
                   operation: str | None = None) -> dict:
        """Return the stable, redacted admission envelope.

        Accepts the transport-error context so the CLI edge can render either
        error alike; the target comes only from the validated decision.
        """
        del remote, operation
        decision = self._decision
        code = decision.get("code")
        if not isinstance(code, str) or code not in _NETWORK_CAPACITY_CODES:
            code = "docker_network_capacity_unavailable"
        target = _admission_target(decision.get("target"))
        recovery = {
            "automatic_cleanup": False,
            "automatic_retry": False,
            "plan": "reviewed_docker_network_capacity",
        }
        # Human guidance is only emitted for a validated opaque target. Never
        # interpolate or forward an arbitrary remote/command value.
        if target["remote"] is not None:
            recovery["guidance"] = self._GUIDANCE
        # Spec 063: a range-exhausted refusal names who holds the subnets and
        # how to free them; both are re-validated here, never subnets.
        table = _admission_allocation_table(decision.get("allocation_table"))
        commands = _admission_release_commands(decision.get("release_commands"))
        if commands:
            recovery["release_commands"] = commands
        payload = {
            "ok": False,
            "status": "blocked",
            "code": code,
            "error": self._ERROR,
            "resource_class": "docker_user_defined_network_subnet",
            "resource_kind": "network",
            "owner_classes": ["sandbox", "foreign", "unattributed"],
            "target": target,
            "capacity": _admission_capacity(decision.get("capacity")),
            "evidence": _admission_evidence(decision.get("evidence")),
            "recovery": recovery,
            "retryable": False,
            "side_effects": {
                "staging_started": False,
                "network_allocation_started": False,
            },
        }
        from sandbox.resources.network_capacity import UNCHECKED_GUIDANCE, unchecked_fields
        unchecked = unchecked_fields(decision)
        if unchecked:
            payload.update(unchecked)
            if target["remote"] is not None:
                recovery.update(guidance=UNCHECKED_GUIDANCE)
        if table:
            payload["allocation_table"] = table
        return payload


class RemoteJobStorageFloorError(RemoteJobAdmissionError):
    """Spec 066: refused because the remote's storage floor would be crossed."""

    _ERROR = "remote job submission blocked by the remote storage floor"
    _GUIDANCE = ("Reclaim space with ./sb workspace reap --remote REMOTE_NAME "
                 "--dry-run, then --confirm, before retrying.")

    def __init__(self, decision: object) -> None:
        super().__init__(decision)
        from sandbox.resources.storage_floor import describe
        self.args = (describe(self._decision),)

    def to_payload(self, *, remote: str | None = None,
                   operation: str | None = None) -> dict:
        from sandbox.resources.storage_floor import refusal_payload
        return refusal_payload(self._decision, remote=remote, detail=str(self))


_RANGE_OWNER_KINDS = frozenset({"workspace", "job", "instance"})
_RANGE_IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,159}$")
_RANGE_RELEASE_COMMAND = re.compile(
    r"\./sb workspace release (?P<ws>[A-Za-z0-9][A-Za-z0-9_.-]{0,127}) --remote (?P<r>[a-z0-9][a-z0-9_-]{0,63}|REMOTE_NAME)"
    r"; \./sb workspace reap --remote (?P=r) --confirm")
_MAX_RANGE_ROWS = 20


def _admission_allocation_table(value: object) -> list[dict]:
    """Whitelist allocation rows: owner and workspace identity and age only."""
    rows = []
    for row in value if isinstance(value, list) else ():
        if len(rows) >= _MAX_RANGE_ROWS:
            break
        if not isinstance(row, dict):
            continue
        kind, owner, workspace = row.get("owner_kind"), row.get("owner_id"), row.get("workspace_id")
        age = _admission_int(row.get("age_seconds"))
        if kind in _RANGE_OWNER_KINDS and isinstance(owner, str) and _RANGE_IDENTIFIER.match(owner) \
                and isinstance(workspace, str) and _RANGE_IDENTIFIER.match(workspace):
            rows.append({"owner_kind": kind, "owner_id": owner, "workspace_id": workspace,
                         "age_seconds": age})
    return rows


def _admission_release_commands(value: object) -> list[str]:
    commands = []
    for command in value if isinstance(value, list) else ():
        if len(commands) >= _MAX_RANGE_ROWS:
            break
        if isinstance(command, str) and _RANGE_RELEASE_COMMAND.fullmatch(command):
            commands.append(command)
    return commands


_MAX_REMOTE_JSON_BYTES = 1_048_576


def _safe_remote_detail(value: object, *, limit: int = 512) -> str:
    """Return bounded controller diagnostics without forwarding credentials."""
    if not isinstance(value, str):
        return ""
    return redact_text(value.strip())[-limit:]


def _is_local_unit_test_command(argv: Sequence[str]) -> bool:
    """True only for a nested ``sb test --local ... unit`` command.

    Unit mode provisions its own instance and tolerates unactivated plugins
    (feedback 3bf0061f), so the transport skips the separate ``sb ensure``
    prefix while keeping it strict for integration and every other command.
    """
    if len(argv) < 3 or argv[0] != "sb" or argv[1] != "test":
        return False
    idx = 2
    has_local = False
    while idx < len(argv):
        token = argv[idx]
        if token == "--":
            return False
        if token == "--local":
            has_local = True
            idx += 1
        elif token in ("--project-dir", "--config-file"):
            idx += 2
        elif token.startswith("--"):
            idx += 1
        else:
            return has_local and token == "unit"
    return False


def _last_json(text: str, *, log_field: str | None = None) -> dict | None:
    """The last JSON object in ``text``, redacted. ``log_field`` holds log text for the reader."""
    if not isinstance(text, str) or len(text.encode("utf-8", errors="replace")) > _MAX_REMOTE_JSON_BYTES:
        return None
    for line in reversed((text or "").splitlines()):
        if len(line.encode("utf-8", errors="replace")) > _MAX_REMOTE_JSON_BYTES:
            continue
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            sanitized = redact_structure(value)
            if not isinstance(sanitized, dict):
                return None
            if isinstance(value.get(log_field), str):
                sanitized[log_field] = redact_text(value[log_field], shown_log=True)
            return sanitized
    return None


_MATERIALIZATION_DETAIL_KEYS = (
    "stage", "error_type", "errno", "reason", "entry", "entry_count",
    "owner_uid", "process_uid", "next_step", "busy_cause", "holder_job_id",
)
_BUSY_CODE = "workspace_materialization_busy"
_HOLDER_JOB_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,159}$")


def _materialization_failure(stdout: object) -> tuple[str, bool, dict] | None:
    """Render the shared materializer's typed refusal as an actionable message.

    The materializer prints one JSON line naming the failed stage, the OS
    cause, and the blocking entry. Only those finite fields are carried; an
    ownership or disk failure is not retryable as-is, a held lock is.
    """
    payload = _last_json(stdout if isinstance(stdout, str) else "")
    if not isinstance(payload, dict) or payload.get("ok") is not False:
        return None
    code = payload.get("code")
    if not isinstance(code, str) or not re.fullmatch(r"[a-z0-9_]{1,64}", code):
        return None
    raw = payload.get("detail") if isinstance(payload.get("detail"), dict) else {}
    detail = {"code": code}
    for key in _MATERIALIZATION_DETAIL_KEYS:
        value = raw.get(key)
        if isinstance(value, bool):
            continue
        if isinstance(value, int):
            detail[key] = value
        elif isinstance(value, str) and value:
            detail[key] = _safe_remote_detail(value, limit=400)
    # A busy cause outside the finite set, or a malformed holder id, is
    # dropped rather than forwarded.
    if detail.get("busy_cause") not in BUSY_CAUSES or code != _BUSY_CODE:
        detail.pop("busy_cause", None)
    holder = detail.get("holder_job_id")
    if not (isinstance(holder, str) and _HOLDER_JOB_ID.fullmatch(holder)) or code != _BUSY_CODE:
        detail.pop("holder_job_id", None)
    parts = [code]
    if detail.get("busy_cause"):
        parts.append(f"({detail['busy_cause']}"
                     + (f", held by job {detail['holder_job_id']}"
                        if detail.get("holder_job_id") else "") + ")")
    if detail.get("stage"):
        parts.append(f"during {detail['stage']}")
    cause = " ".join(str(detail[key]) for key in ("errno", "reason") if detail.get(key))
    if cause:
        parts.append(f"({cause})")
    if detail.get("entry"):
        owner = (f", owner uid {detail['owner_uid']}" if "owner_uid" in detail else "")
        parts.append(f"on '{detail['entry']}'{owner}")
    message = " ".join(parts)
    if detail.get("next_step"):
        message += f"; next: {detail['next_step']}"
    retryable = code == _BUSY_CODE
    return message, retryable, detail


def _workspace_busy_error(message: str, detail: dict) -> RemoteJobWorkspaceBusy | None:
    """The typed busy refusal for a materializer failure detail, else None."""
    if detail.get("code") != _BUSY_CODE:
        return None
    return RemoteJobWorkspaceBusy(
        message, busy_cause=detail.get("busy_cause"),
        holder_job_id=detail.get("holder_job_id"), detail=detail)


def _control_succeeded(payload: dict) -> bool:
    """Whether a zero-exit control payload is a success.

    job-cancel, job-retry and job-cleanup print the bare job snapshot, which
    has no ``ok`` field. Requiring ``ok: true`` turned every successful remote
    cancel into a transport error, so a snapshot with a job id also counts.
    """
    if payload.get("ok") is True:
        return True
    return "ok" not in payload and isinstance(payload.get("job_id"), str)


def _error_detail(payload: dict | None, result: object) -> str:
    """Return a bounded controller diagnostic without echoing retained output.

    A failed control command can still put a valid-looking job page on stdout
    before the transport notices truncation or a non-zero exit.  Treat stdout
    as data, not an error channel: surfacing its tail can disclose retained
    job logs and makes a malformed page look like a usable diagnostic.  The
    controller's stderr remains a bounded diagnostic after redaction.
    """
    output = getattr(result, "stdout", "")
    if isinstance(output, str):
        observed_bytes = len(output.encode("utf-8", errors="replace"))
        if observed_bytes > _MAX_REMOTE_JSON_BYTES:
            return (
                f"response_too_large: {observed_bytes} bytes exceeds "
                f"{_MAX_REMOTE_JSON_BYTES}; use a smaller job-list --limit "
                "and continue with --cursor-job-id"
            )
    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, dict):
            message = error.get("message") or error.get("detail") or error.get("code")
            if isinstance(message, str) and message.strip():
                return _safe_remote_detail(message)
        elif isinstance(error, str) and error.strip():
            return _safe_remote_detail(error)
        code = payload.get("code")
        if isinstance(code, str) and code.strip():
            return _safe_remote_detail(code)
        message = payload.get("message")
        if isinstance(message, str) and message.strip():
            return _safe_remote_detail(message)
    detail = getattr(result, "stderr", "")
    if isinstance(detail, str) and detail.strip():
        if "Traceback (most recent call last)" in detail:
            # Checked before the text is cut to its tail: a frame names a
            # server path, and a cut inside one no longer looks like a frame.
            # Only the exception's own line is kept.
            detail = detail.strip().splitlines()[-1]
        safe = _safe_remote_detail(detail)
        if safe:
            return safe
    returncode = getattr(result, "returncode", 1)
    if returncode == 0:
        if not isinstance(output, str) or not output.strip():
            return "remote command produced no output"
        if payload is None:
            return "remote command output contained no valid JSON"
        if isinstance(payload, dict) and payload.get("ok") is not True:
            status = payload.get("status")
            if isinstance(status, str) and status.strip():
                return f"remote status {status}"
            return "remote command returned unsuccessful response"
    return f"remote exit code {returncode}"


def _require_submission_ack(payload: object, *, aggregate: bool = False,
                            expected_policy: dict | list[dict] | None = None) -> dict:
    """Require an explicit accepted acknowledgement with a durable identity."""
    if not isinstance(payload, dict) or payload.get("ok") is not True:
        raise ValueError("remote acceptance acknowledgement is not successful")
    if aggregate:
        validate_ack_job_id(payload.get("parent_job_id"), label="parent job id")
        children = payload.get("children", ())
        if not isinstance(children, list):
            raise ValueError("remote acceptance acknowledgement has invalid children")
        for child in children:
            if not isinstance(child, dict):
                raise ValueError("remote acceptance acknowledgement has invalid child")
            _require_submission_ack(child)
    else:
        validate_ack_job_id(payload.get("job_id"))
    status = payload.get("status")
    if status != "accepted":
        raise ValueError("remote acceptance acknowledgement is missing status=accepted")
    if expected_policy is not None:
        if aggregate:
            children = payload.get("children", ())
            expected = expected_policy if isinstance(expected_policy, list) else [expected_policy] * len(children)
            if len(expected) != len(children) or any(
                    child.get("execution_policy") != policy
                    for child, policy in zip(children, expected)):
                raise ValueError("remote acceptance acknowledgement is missing exact execution policy")
        elif payload.get("execution_policy") != expected_policy:
            raise ValueError("remote acceptance acknowledgement is missing exact execution policy")
    return payload


def _decode_job_page(payload: object) -> dict:
    """Decode the feature-owned top-level list envelope exactly once."""
    if not isinstance(payload, dict) or payload.get("ok") is not True:
        raise ValueError("job-list response must be a top-level ok object")
    if "data" in payload:
        raise ValueError("job-list response must expose top-level jobs")
    rows = payload.get("jobs")
    if not isinstance(rows, list) or any(not isinstance(item, dict) for item in rows):
        raise ValueError("job-list response jobs must be a top-level list of objects")
    return payload


# Bound for the post-run and pre-refresh ownership repair (seconds).
OWNERSHIP_REPAIR_TIMEOUT = 300


def ownership_repair_command(sb: str, workspace_path: str) -> str:
    """Fail-soft repair of root-owned entries in one workspace bind mount.

    Always exits 0: a failed repair reports one stderr line and never replaces
    the status of the command it follows or the refresh it precedes.
    """
    return (shlex.join(["timeout", "-k", "5", str(OWNERSHIP_REPAIR_TIMEOUT + 30), sb,
                        "exec", "--local", "--repair-workspace-ownership",
                        "--project-dir", workspace_path,
                        "--timeout", str(OWNERSHIP_REPAIR_TIMEOUT)])
            + " || true")


def with_ownership_repair(command: str, sb: str, workspace_path: str) -> str:
    """Run ``command``, repair workspace ownership, and keep its exit status."""
    return (f"{{ {command}; }}; sandbox_rc=$?; "
            f"{ownership_repair_command(sb, workspace_path)} >&2; exit $sandbox_rc")


def _foreign_owner_refusal(stdout: object) -> bool:
    """Whether a materializer refusal is the root-owned-entry case."""
    payload = _last_json(stdout if isinstance(stdout, str) else "")
    detail = payload.get("detail") if isinstance(payload, dict) else None
    if not isinstance(detail, dict):
        return False
    owner, process = detail.get("owner_uid"), detail.get("process_uid")
    return (detail.get("errno") in {"EACCES", "EPERM"} and isinstance(owner, int)
            and not isinstance(owner, bool) and owner != process)


def refresh_with_self_heal(run: Callable[[str], object], refresh: str, sb: str,
                           workspace_path: str, *,
                           deadline_monotonic: float | None = None) -> tuple[object, bool]:
    """Refresh a workspace; on a root-owned-entry refusal repair once and retry.

    A workspace polluted before post-run repair existed (or by a run that was
    killed before it) heals on its next refresh instead of failing forever.
    Returns the final result and whether a repair was attempted.

    With ``deadline_monotonic`` the refresh, repair and second refresh share
    that one deadline: a step that would start with less than a second left
    (the smallest SSH timeout) is skipped and the last result is returned, so
    the steps together never outlast it.
    """
    def expired() -> bool:
        return (deadline_monotonic is not None
                and deadline_monotonic - time.monotonic() < 1)

    result = run(refresh)
    if getattr(result, "returncode", 1) != 1 or not _foreign_owner_refusal(
            getattr(result, "stdout", "")):
        return result, False
    if expired():
        return result, False
    run(ownership_repair_command(sb, workspace_path))
    if expired():
        return result, True
    return run(refresh), True


def workspace_refresh_command(source_path: str, workspace_path: str, *,
                              sandbox_root: str | None = None, source_proof=None,
                              request_id=None, project_identity=None) -> str:
    """Render the shared materializer with shell-safe argument quoting."""
    argv = [
        "python3", "-m", "sandbox.workspaces.checkout", "materialize",
        "--source", source_path, "--workspace", workspace_path,
        "--label", "remote",
    ]
    if source_proof is not None:
        argv.extend(['--source-content-digest', source_proof['content_digest'],
                     '--source-identity', source_proof['identity'], '--source-commit', source_proof['commit']])
        if request_id:
            argv.extend(['--request-id', request_id])
        if project_identity:
            argv.extend(['--project-identity', project_identity])
    if sandbox_root is not None:
        argv[:0] = ["env", f"PYTHONPATH={sandbox_root}"]
    return shlex.join(argv)


# Control commands that change nothing on the remote, so one may be sent again.
READ_ONLY_CONTROLS = frozenset({
    "job-status", "job-list", "job-metrics", "job-artifacts", "job-artifact-get",
    "job-capabilities", "job-output",
})
# resolve_sandbox_home's default budget, which a one-trip read no longer spends apart.
HOME_LOOKUP_TIMEOUT = 15
ADOPTION_LOOKUP_TIMEOUT = 15


class RemoteJobTransport:
    """Deploy then exchange compact job-control JSON, never child stdio pipes."""

    def __init__(self, *, deploy: Callable, ssh_run: Callable, remote_lookup: Callable,
                 remote_sb_path: Callable | None = None,
                 sync_submit: Callable | None = None,
                 readiness: Callable | None = None) -> None:
        self.deploy = deploy
        # Optional lap timer (PhaseClock.lap) for submit_server_cli's phases.
        self.phase: Callable[[str], None] | None = None
        # Spec 063 US2: ``readiness(project_root, remote_name)`` refuses with
        # sandbox.readiness.errors.RemoteNotReadyError before any transfer. Submission sites pass
        # ``sandbox.readiness.gate.require_ready``; control-only calls do not.
        self.readiness = readiness
        self.readiness_proof = None  # the proof the last submission's gate passed
        self.ssh_run = ssh_run
        self.remote_lookup = remote_lookup
        self.sync_submit = sync_submit
        self._deploy_accepts_push_timeout = self._accepts_keyword(
            deploy, "push_timeout"
        )
        # The VPS runtime is staged under SANDBOX_HOME; its CLI is not
        # necessarily on PATH.  Keep the path policy injected by the remote
        # adapter so this transport remains runtime-neutral and testable.
        self.remote_sb_path = remote_sb_path or (lambda _remote: "sb")

    @staticmethod
    def _accepts_keyword(callable_obj: Callable, name: str) -> bool:
        try:
            parameters = inspect.signature(callable_obj).parameters.values()
        except (TypeError, ValueError):
            return False
        return any(
            parameter.name == name
            or parameter.kind is inspect.Parameter.VAR_KEYWORD
            for parameter in parameters
        )

    def _remote_command(self, remote: dict, argv: list[str], *, deadline: float | None = None) -> str:
        mapped = None
        shared = deadline is not None and self._accepts_keyword(self.remote_sb_path, "deadline")
        try:
            sb_path = (self.remote_sb_path(remote, deadline=deadline) if shared
                       else self.remote_sb_path(remote))
        except Exception as exc:
            # Resolving the remote sb path resolves the remote home over SSH;
            # its timeout is a typed, retryable outcome, not a traceback.
            mapped = remote_timeout_error(exc)
            if mapped is None:
                raise
        if mapped is not None:
            raise mapped from None
        return shlex.join([sb_path, *argv])

    def _run(self, remote: dict, command: str, *, timeout: float, input_data: bytes | None = None,
             deadline: float | None = None):
        """Sever arbitrary runner failures from the public transport error."""
        from sandbox.remote_runtime import tailnet_ssh
        options = self._read_ssh_options(timeout, deadline)
        failed = False
        refusal = None
        try:
            result = (self.ssh_run(remote, command, **options) if input_data is None
                      else run_with_input(self.ssh_run, remote, command, timeout, input_data))
        except Exception as exc:
            # Raise after leaving the handler so the raw exception is neither
            # the cause nor context of the bounded public error.
            failed = True
            result = None
            if tailnet_ssh.joined(remote) and tailnet_ssh.symptom(exc) == tailnet_ssh.CHECK_REQUIRED:
                refusal = tailnet_ssh.refusal_error(remote, tailnet_ssh.CHECK_REQUIRED)
            elif isinstance(exc, subprocess.TimeoutExpired):
                refusal = remote_timeout_error(exc)
        if refusal is not None:
            raise refusal from None
        if failed:
            error = RemoteJobTransportError("remote job transport runner failed")
            error.connection_failed = True
            raise error from None
        if getattr(result, "returncode", 0) != 0:
            def probe():
                return self.ssh_run(remote, tailnet_ssh.PROBE_COMMAND,
                                    **self._read_ssh_options(tailnet_ssh.PROBE_TIMEOUT, deadline))

            refusal = tailnet_ssh.refusal_error(remote, tailnet_ssh.classify(
                remote, result, probe))
            if refusal is not None:
                raise refusal
            if ssh_connect_timed_out(result):
                error = RemoteSshTimeout(
                    "SSH connection timed out; check remote reachability before trying again")
                error.connection_failed = True
                raise error
        return result

    @staticmethod
    def _read_timeout(timeout: float, deadline: float | None) -> float:
        if deadline is None:
            return timeout
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RemoteSshTimeout("the remote job read budget expired")
        return min(timeout, remaining)

    def _read_ssh_options(self, timeout: float, deadline: float | None) -> dict:
        options = {"timeout": self._read_timeout(timeout, deadline)}
        if deadline is not None and self._accepts_keyword(self.ssh_run, "deadline"):
            options["deadline"] = deadline
        return options

    def _read_remote(self, name: str, deadline: float | None):
        if deadline is not None:
            remaining = self._read_timeout(ADOPTION_LOOKUP_TIMEOUT, deadline)
            if self._accepts_keyword(self.remote_lookup, "budget_seconds"):
                return self.remote_lookup(name, budget_seconds=remaining)
        return self.remote_lookup(name)

    def _read(self, remote: dict, argv: list[str], *, timeout: int,
              deadline: float | None = None):
        """Run one read-only ``sb`` command, in one round trip when possible.

        The path policy may offer a ``shell_word`` for the staged CLI. A lost
        connection is then handled by the ordinary way below, which looks the
        path up first with its retries and typed errors. That may send the
        command a second time, so only commands that change nothing use this.

        The policy may also offer ``control_read``, which needs no SSH login.
        A wait gives the read a shared deadline. It leaves further SSH retries
        to the observer, which can stop or resume without touching the job.
        """
        control_read = getattr(self.remote_sb_path, "control_read", None)
        if callable(control_read):
            if deadline is not None and self._accepts_keyword(control_read, "deadline"):
                control_read = functools.partial(control_read, deadline=deadline)
            result = control_read(remote, argv, self._read_timeout(timeout, deadline))
            if isinstance(result, subprocess.CompletedProcess):
                return result
        from sandbox.core._remote import _transient_ssh_failure
        offer = getattr(self.remote_sb_path, "shell_word", None)
        word = offer(remote) if callable(offer) else None
        if isinstance(word, str):
            # The budgets of the lookup and of the command, now one trip.
            result = self._run(remote, f"{word} {shlex.join(argv)}", timeout=timeout + HOME_LOOKUP_TIMEOUT,
                               deadline=deadline)
            if deadline is not None or _transient_ssh_failure(result) is None:
                return result
        self._read_timeout(timeout, deadline)
        command = self._remote_command(remote, argv, deadline=deadline)
        return self._run(remote, command, timeout=timeout, deadline=deadline)

    def _execution_remote(self, name: str, *, installed_revision: str | None = None) -> dict:
        """Resolve a provisioned execution target before any deployment side effect."""
        remote = self.remote_lookup(name)
        if not isinstance(remote, dict) or not remote.get("provisioned"):
            raise RemoteJobTransportError("remote is not provisioned")
        if installed_revision is not None and remote.get("joined") is True:
            raise RemoteJobTransportError("legacy job readiness requires an unjoined registration",
                                          retryable=False)
        capabilities = remote.get("capabilities")
        required = {"job.exec", "job.execution-policy.v1", ACCEPTANCE_CONTRACT}
        if remote.get('joined') is True:
            from sandbox.remote_runtime.execution_capabilities import adopt_execution_capabilities
            remote = adopt_execution_capabilities(name, remote,
                lambda argv: self.control(name, argv, timeout=15))
            capabilities = remote.get('capabilities')
        recorded = (isinstance(capabilities, (list, tuple, set))
                    and all(isinstance(value, str) for value in capabilities))
        if (installed_revision is not None or not recorded
                or not (required | {'job.source-content.v1'}).issubset(capabilities)):
            # The recorded list is written only by provision: a remote provisioned
            # before a contract existed, then migrated, serves it without listing
            # it. Ask the installed runtime, bound to the recorded marker and
            # revision, instead of refusing on the stale record.
            observed = self.control(name, ['job-capabilities'], timeout=15)
            service = remote.get('mcp_service') or {}
            if (not isinstance(observed, dict) or observed.get('ok') is not True
                    or type(observed.get('schema_version')) is not int or observed['schema_version'] != 1
                    or not isinstance(observed.get('capabilities'), list)
                    or any(not isinstance(value, str) for value in observed.get('capabilities', ()))
                    or not isinstance(service, dict)
                    or (installed_revision is not None
                        and service.get('runtime_revision') != installed_revision)
                    or any(not isinstance(service.get(field), str)
                           or re.fullmatch(r'[0-9a-f]{24}', service[field]) is None
                           or observed.get(field) != service[field]
                           for field in ('ownership_marker', 'runtime_revision'))):
                raise RemoteJobTransportError('installed measured-source capability is unavailable; no job submitted', retryable=False)
            if not required.issubset(observed['capabilities']):
                raise RemoteJobTransportError(
                    "remote does not support the required execution-policy and retained acceptance contracts; "
                    "update the selected remote before submitting jobs")
            if 'job.source-content.v1' not in observed['capabilities']:
                raise RemoteJobTransportError('installed measured-source capability is unavailable; no job submitted', retryable=False)
        return remote

    def check_execution(self, name: str, *, installed_revision: str | None = None) -> None:
        """Raise what a job submission to ``name`` would raise before its deploy."""
        self._execution_remote(name, installed_revision=installed_revision)

    def _lap(self, phase: str) -> None:
        if self.phase is not None:
            self.phase(phase)

    def _deploy(self, remote: dict, project_root: str,
                *, deployment_timeout: int | None = None,
                pinned_commit: str | None = None, start_ref: str | None = None) -> dict:
        """Deploy once, translating only the policy admission refusal.

        ``pinned_commit`` (a ``--source-commit`` checked against the tree)
        is handed to the deploy, which then publishes that exact commit
        object rather than whatever ``HEAD`` names when it pushes.
        """
        # Keep this import lazy: the core remote adapter imports this transport
        # for workspace helpers, so importing it at module load would create a
        # cycle in callers that only need the local transport contract.
        from sandbox.core._remote import (
            NetworkCapacityAdmissionError,
            RemoteHomeResolutionTimeout,
            RemotePushTimeout,
            SourceNotGitCheckout,
            current_files_command,
            push_limit_advice,
            remote_push_timeout_for_deadline,
            require_git_checkout,
        )

        from sandbox.resources.storage_floor import StorageFloorAdmissionError

        caught = False
        floor_decision = None
        timed_out = False
        push_expired = None
        decision = None
        source_refusal = None
        home_timeout = None
        if getattr(self.deploy, "requires_git_checkout", False) is True:
            # Check the source locally before the deploy's first remote call
            # (admission probe, deploy-repo creation): a non-git directory is
            # a definite refusal, not a transport failure.
            try:
                require_git_checkout(project_root)
            except SourceNotGitCheckout as exc:
                source_refusal = exc
        if source_refusal is not None:
            raise RemoteJobSourceNotGitCheckout(
                str(source_refusal), detail=source_refusal.detail()) from None
        deploy_kwargs = {}
        if deployment_timeout is not None and self._deploy_accepts_push_timeout:
            deploy_kwargs["push_timeout"] = remote_push_timeout_for_deadline(
                deployment_timeout
            )
        deploy_kwargs.update(job_deploy_options(self.deploy, start_ref=start_ref))
        # A local keyword of the deploy call, not a remote payload key.
        pin = (dict(pinned_commit=pinned_commit) if pinned_commit is not None
               and self._accepts_keyword(self.deploy, "pinned_commit") else {})
        try:
            deployed = self.deploy(remote, project_root, **deploy_kwargs, **pin)
        except NetworkCapacityAdmissionError as exc:
            caught = True
            decision = getattr(exc, "decision", None)
        except StorageFloorAdmissionError as exc:
            floor_decision = getattr(exc, "decision", None) or {}
        except subprocess.TimeoutExpired:
            # A source push can time out before the durable job exists. Keep
            # the transport boundary typed and actionable instead of leaking
            # the subprocess command (which may contain a private path) as a
            # raw traceback to CLI/MCP callers.
            timed_out = True
        except RemotePushTimeout as exc:
            timed_out = True
            push_expired = (exc.timeout_seconds, exc.sent)
        except RemoteHomeResolutionTimeout as exc:
            home_timeout = remote_timeout_error(exc)
        except SourceNotGitCheckout as exc:
            source_refusal = exc
        if home_timeout is not None:
            raise home_timeout from None
        if source_refusal is not None:
            raise RemoteJobSourceNotGitCheckout(
                str(source_refusal), detail=source_refusal.detail()) from None
        if timed_out:
            # Raise after leaving the handler so the private subprocess
            # exception is not retained as the public exception context.
            if push_expired is None:
                raise RemoteJobTransportError(
                    "remote source deployment timed out before job acceptance; "
                    "retry with --local or inspect the remote deployment state before replaying"
                ) from None
            limit, sent = push_expired
            raise RemoteJobSourcePushTimeout(
                f"remote source deployment timed out after {limit} seconds before job acceptance; "
                + (f"Git had sent {sent}; " if sent else "")
                + push_limit_advice(limit, "--timeout SECONDS")
                + "; for a command that needs only the current files, "
                f"`{current_files_command()}` sends them without Git history") from None
        if floor_decision is not None:
            raise RemoteJobStorageFloorError(floor_decision) from None
        if caught:
            # Raising outside the except block keeps both __cause__ and
            # __context__ empty while still making the translation explicit.
            raise RemoteJobAdmissionError(decision) from None
        return deployed

    # ``without_source``: the command needs no project files, so nothing is
    # uploaded. It runs in a server folder kept for this project's such jobs.
    def submit(self, submission, *, without_source: bool = False) -> dict:
        if submission.target_kind != "remote" or not submission.remote_name:
            raise RemoteJobTransportError("remote transport requires a remote submission")
        _require_storable_argv(submission.argv)
        if without_source:
            _require_plain_command(submission)
        if submission.sync_relationship_id is not None and self.sync_submit is None:
            raise RemoteJobTransportError(
                "synchronized job execution is unavailable without an enforced source authority"
            )
        pinned_commit = _require_explicit_source_commit(submission)
        remote = self._execution_remote(submission.remote_name)
        if self.readiness is not None:
            self.readiness_proof = self.readiness(
                submission.project_root, submission.remote_name, submission)
        if submission.sync_relationship_id is not None:
            capabilities = remote.get("capabilities")
            if not isinstance(capabilities, (list, tuple, set)) or \
                    "job.sync-generation.v1" not in capabilities:
                raise RemoteJobTransportError(
                    "remote does not support generation-pinned job execution"
                )
            try:
                accepted = redact_structure(self.sync_submit(remote, submission))
                _require_submission_ack(accepted)
                require_retained_acceptance(accepted, request_id=submission.request_id)
                generation = accepted.get("generation")
                projection = accepted.get("projection")
                expected_projection = {
                    "read_only": submission.source_access == "managed_read_only",
                    "isolated": submission.source_access == "isolated_copy",
                    "artifact_only_output": submission.source_access == "isolated_copy",
                }
                if not isinstance(generation, dict) or generation != {
                    "relationship_id": submission.sync_relationship_id,
                    "generation_id": submission.sync_generation_id,
                    "source_access": submission.source_access,
                }:
                    raise ValueError("generation-pinned acceptance identity is incomplete")
                if not isinstance(projection, dict) or projection != expected_projection:
                    raise ValueError("generation-pinned projection proof is incomplete")
            except RemoteJobTransportError:
                raise
            except Exception:
                raise RemoteJobTransportError(
                    "generation-pinned job acceptance is invalid"
                ) from None
            allowed = (
                "ok", "status", "job_id", "kind", "target", "workspace",
                "output_profile", "source", "deadline", "execution_policy",
                "cleanup_policy", "idempotent_replay", "generation",
                "projection", "queue", "lifecycle", "termination_reason",
                "acceptance_contract", "request_id", "request_digest",
            )
            return {key: accepted[key] for key in allowed if key in accepted}
        if without_source:
            return self._submit_deployed(remote, None, submission)
        deployed = self._deploy(
            remote, submission.project_root,
            deployment_timeout=submission.deadline_seconds,
            pinned_commit=pinned_commit, start_ref=own_start_ref(remote),
        )
        if not staged_source.is_staged(deployed):  # Else measured when it is staged.
            self._validate_deployment(deployed)
        # Defense in depth: the staged receipt must still name the pinned
        # commit with a clean tree before any workspace or job write.
        return self._submit_deployed(remote, deployed, submission, pinned_commit=pinned_commit)

    def submit_server_cli(self, submission, remote: dict, capability: dict, *,
                          without_source: bool = False, deadline: float | None = None) -> dict:
        """Use the installed fixed CLI contract, without project instance ensure.

        ``without_source``: the command reads no checkout, so nothing is uploaded
        or copied. The job runs in the server's own ``--here`` folder.
        """
        from dataclasses import replace
        from sandbox.application.server_cli import KIND, CONTRACT, validate_target_metadata
        capabilities = capability.get('capabilities')
        if (submission.kind != KIND or submission.target_kind != 'remote'
                or remote.get('joined') is not True or remote.get('control_transport') != 'tailscale'
                or not isinstance(capabilities, (list, tuple, set))
                or any(not isinstance(value, str) for value in capabilities)
                or not {CONTRACT, ACCEPTANCE_CONTRACT, 'job.source-content.v1'}.issubset(capabilities)):
            raise RemoteJobTransportError('installed server CLI capability is unavailable', retryable=False)
        require_safe_argv(submission.argv)
        provenance = dict(submission.execution_policy_provenance or {})
        provenance.update({'server_cli.target_identity': capability['target_identity'],
                           'server_cli.runtime_revision': capability['runtime_revision'],
                           'server_cli.ownership_marker': capability['ownership_marker'],
                           'server_cli.remote_name': submission.remote_name})
        # Interface addresses come from this authenticated receiver observation,
        # never a stale controller origin or its SSH/Tailnet destination.
        observed = validate_target_metadata(capability.get('target_metadata', {}))
        routing = validate_target_metadata({
            **{key: remote[key] for key in ('front_door', 'mcp_port')
               if key in remote and remote[key] is not None},
            **{key: observed[key] for key in ('origin_ipv4', 'origin_ipv6', 'tailscale_host')
               if key in observed}})
        provenance['server_cli.target_metadata'] = json.dumps(routing, sort_keys=True, separators=(',', ':'))
        submission = replace(submission, execution_policy_provenance=provenance)
        if without_source:
            budget = {} if deadline is None else {"deadline": deadline}
            return self._submit_deployed(remote, None, submission, **budget)
        self._lap('source_upload')
        try:
            deployed = self._deploy(remote, submission.project_root,
                                    deployment_timeout=submission.deadline_seconds)
            self._validate_deployment(deployed)
        except Exception as exc:
            # Nothing was submitted yet: the caller may report this request
            # as not accepted instead of unknown.
            exc.server_cli_not_submitted = True
            raise
        return self._submit_deployed(remote, deployed, submission)

    def submit_many(self, submissions: list) -> dict:
        """Accept matrix children after one exact-tree deployment.

        A matrix is a control-plane fan-out, not a reason to rsync the same
        uncommitted tree repeatedly.  All children must deliberately target
        one provisioned remote and one project root; callers use separate
        batches for different remotes/projects.
        """
        if not submissions:
            return []
        if any(item.sync_relationship_id is not None for item in submissions):
            raise RemoteJobTransportError(
                "synchronized matrix execution requires an explicit batch source authority"
            )
        for item in submissions:
            _require_storable_argv(item.argv)
        first = submissions[0]
        if (first.target_kind != "remote" or not first.remote_name or
                any(item.target_kind != "remote" or item.remote_name != first.remote_name or
                    item.project_root != first.project_root for item in submissions)):
            raise RemoteJobTransportError("remote matrix children must share one remote and project")
        remote = self._execution_remote(first.remote_name)
        if self.readiness is not None:
            self.readiness_proof = self.readiness(first.project_root, first.remote_name, first)
        deployed = self._deploy(
            remote, first.project_root,
            deployment_timeout=max(item.deadline_seconds for item in submissions),
        )
        self._validate_deployment(deployed)
        plan = []
        expected_source = deployed_source(deployed)
        for item in submissions:
            workspace_path = self._prepare_workspace_waiting(remote, deployed["target_path"], item.workspace_label,
                source_proof=deployed, request_id=item.request_id, project_identity=item.project_identity)
            argv = list(item.argv)
            # Matrix coordinators execute their explicit child argv on the
            # VPS. Match single-job submission and bind nested Sandbox CLI
            # invocations to the staged runtime rather than the host PATH.
            if argv[:1] == ["sb"]:
                argv[0] = self.remote_sb_path(remote)
            plan.append({"kind": item.kind, "workspace": item.workspace_label, "project_dir": workspace_path,
                 "materialization_source_root": deployed["target_path"],
                 "project_identity": item.project_identity,
                 "argv": argv,
                 "timeout": item.deadline_seconds, "workspace_mode": item.workspace_mode,
                 "cwd_relative": item.cwd_relative, "execution_profile": item.execution_profile,
                 "output_profile": item.output_profile, "deadline_source": item.deadline_source,
                 "execution_policy": {
                     "execution_profile": item.execution_profile,
                     "deadline_seconds": item.deadline_seconds,
                     "deadline_source": item.deadline_source,
                     "deadline_reminder": item.deadline_reminder,
                     "stall_seconds": item.stall_seconds,
                     "cancel_grace_seconds": item.cancel_grace_seconds,
                     "cancel_on_stall": item.cancel_on_stall,
                     "cleanup_policy": item.cleanup_policy,
                     "provenance": dict(item.execution_policy_provenance or {}),
                 },
                 "environment_keys": list(item.environment_keys),
                 "request_id": item.request_id, "cleanup_policy": item.cleanup_policy,
                 "execution_policy_provenance": dict(item.execution_policy_provenance or {}),
                 "depends_on": list(item.depends_on), "failure_policy": item.failure_policy,
                 "compatibility_differences": list(item.compatibility_differences),
                 "artifact_paths": list(item.artifact_paths),
                 "source": {key: expected_source[key] for key in ('identity', 'commit', 'dirty_digest', 'content_digest')}})
        encoded = base64.b64encode(json.dumps(plan, sort_keys=True, separators=(",", ":")).encode()).decode()
        args = ["job-matrix", "--local", "--project-dir", deployed["target_path"],
                "--project-identity", first.project_identity,
                "--timeout", str(max(item.deadline_seconds for item in submissions)),
                "--output-profile", first.output_profile, "--spec-json", encoded, "--json"]
        unknown = {'acceptance': 'unknown', 'request_count': len(submissions),
            'requests': [{'request_id': item.request_id, 'workspace': item.workspace_label}
                         for item in submissions[:32]], 'truncated': len(submissions) > 32}
        from sandbox.transports import lost_job_answer, lost_matrix_answer
        ledger = lost_job_answer.pinned(self, remote)
        try:
            result = self._run(remote, self._remote_command(remote, args),
                               timeout=30 + 10 * len(submissions))
        except RemoteJobTransportError:
            message, detail = lost_matrix_answer.describe(ledger, submissions, unknown)
            raise RemoteJobTransportError(message, retryable=False, detail=detail) from None
        payload = _last_json(getattr(result, "stdout", ""))
        if getattr(result, "returncode", 1) != 0 or not payload or payload.get("ok") is not True:
            message, detail = f"remote matrix acceptance failed: {_error_detail(payload, result)}", unknown
            if getattr(result, "returncode", 1) == 255 or not payload:
                # Not a refusal: the connection or the answer was lost, maybe after acceptance.
                message, detail = lost_matrix_answer.describe(ledger, submissions, unknown, message)
            raise RemoteJobTransportError(message, retryable=False, detail=detail)
        try:
            require_retained_acceptance(payload, request_id=None, source=expected_source)
            children = payload.get('children')
            if (not isinstance(children, list) or len(children) != len(submissions)
                    or any(not isinstance(child, dict) or not isinstance(child.get('workspace'), str)
                           for child in children)):
                raise ValueError('remote matrix acceptance children are invalid')
            by_workspace = {child.get('workspace'): child for child in children}
            if len(by_workspace) != len(children) or set(by_workspace) != {item.workspace_label for item in submissions}:
                raise ValueError('remote matrix acceptance workspaces are mismatched')
            ordered = [by_workspace[item.workspace_label] for item in submissions]
            for item, child in zip(submissions, ordered):
                require_retained_acceptance(child, request_id=item.request_id, source=expected_source)
            _require_submission_ack({**payload, 'children': ordered}, aggregate=True,
                                    expected_policy=[{
                                        "profile": item.execution_profile,
                                        "deadline_seconds": item.deadline_seconds,
                                        "deadline_source": item.deadline_source,
                                        "deadline_reminder": item.deadline_reminder,
                                        "stall_seconds": item.stall_seconds,
                                        "cancel_grace_seconds": item.cancel_grace_seconds,
                                        "cancel_on_stall": item.cancel_on_stall,
                                        "cleanup_policy": item.cleanup_policy,
                                        "provenance": dict(item.execution_policy_provenance or {}),
                                    } for item in submissions])
        except ValueError as exc:
            raise RemoteJobTransportError(f"remote matrix acceptance failed: {exc}",
                retryable=False, detail=unknown) from exc
        return {**payload, "target": {"kind": "remote", "remote": first.remote_name,
                                        "workspace": first.workspace_label},
                "workspace_path": deployed["target_path"]}

    # Bounded pre-acceptance wait for a busy workspace. It applies only when
    # the remote proves a transient lock conflict (TRANSIENT_BUSY_CAUSES);
    # an admitted job owning the workspace, or a bare busy code from an older
    # runtime, is returned at once.
    workspace_busy_wait_seconds: float = 30.0
    _busy_initial_delay = 0.5
    _busy_max_delay = 5.0
    # A retry is never started with less than this much budget left. A loaded
    # host can take more than a second per SSH round trip, so a shorter retry
    # only times out and hides the busy cause behind remote_ssh_timeout.
    _busy_min_retry_seconds = 10.0

    def _prepare_workspace_waiting(self, remote: dict, source_path: str, label: str, *,
                                   source_proof=None, request_id=None, project_identity=None) -> str:
        budget = max(0.0, float(self.workspace_busy_wait_seconds or 0))
        deadline = time.monotonic() + budget
        delay = self._busy_initial_delay
        # The first attempt keeps its normal SSH timeout; every retry must fit
        # inside the remaining budget, so it is skipped when less than
        # _busy_min_retry_seconds is left, and each of its steps (refresh,
        # ownership repair, refresh) takes its SSH timeout from what is left of
        # this one deadline. A retry that times out reports the busy refusal
        # it was retrying, not the timeout its capped budget caused.
        retry_deadline = None
        last_busy = None
        while True:
            try:
                return self._prepare_workspace(
                    remote, source_path, label, source_proof=source_proof,
                    request_id=request_id, project_identity=project_identity,
                    deadline_monotonic=retry_deadline)
            except RemoteJobWorkspaceBusy as busy:
                last_busy = busy
                remaining = deadline - time.monotonic()
                if not busy.transient or remaining < self._busy_min_retry_seconds:
                    raise
                pause = min(remaining - self._busy_min_retry_seconds,
                            delay * random.uniform(0.5, 1.0))
                time.sleep(max(0.0, pause))
                delay = min(self._busy_max_delay, delay * 2)
                remaining = deadline - time.monotonic()
                if remaining < self._busy_min_retry_seconds:
                    raise
                retry_deadline = deadline
            except RemoteJobTransportError as error:
                if (last_busy is None or error.code != RemoteSshTimeout.code
                        or staged_source.is_staged(source_proof)):  # May have published: unknown.
                    raise
                raise last_busy from error

    def _prepare_workspace(self, remote: dict, source_path: str, label: str, *,
                           source_proof=None, request_id=None, project_identity=None,
                           deadline_monotonic: float | None = None) -> str:
        # Project resolution derives a slug from the deployed workspace name;
        # use hyphens so the copied path remains a valid project root.
        workspace_path = staged_source.workspace_path(source_path, label)
        # Preserve top-level directory inodes already used by nested Compose
        # bind mounts while replacing their contents and pruning stale dirs.
        sandbox_root = str(PurePosixPath(self.remote_sb_path(remote)).parent)
        if staged_source.is_staged(source_proof):
            command, payload = staged_source.stage_request(
                source_path, label, sandbox_root=sandbox_root, deployed=source_proof,
                request_id=request_id, project_identity=project_identity)
        else:
            payload, command = None, workspace_refresh_command(
                source_path, workspace_path, sandbox_root=sandbox_root,
                source_proof=source_proof, request_id=request_id, project_identity=project_identity,
            )

        def timeout_for(text: str) -> int:
            base = (OWNERSHIP_REPAIR_TIMEOUT + 60 if "repair-workspace-ownership" in text
                    else 120 if payload is None else staged_source.STAGE_SECONDS)
            if deadline_monotonic is None:
                return base
            remaining = max(1, int(deadline_monotonic - time.monotonic()))
            return min(base, remaining)

        result, repaired = refresh_with_self_heal(
            lambda text: self._run(remote, text, timeout=timeout_for(text), **(
                dict(input_data=payload) if payload is not None and text == command else {})),
            command, self.remote_sb_path(remote), workspace_path,
            deadline_monotonic=deadline_monotonic)
        code = getattr(result, "returncode", 1)
        if payload is not None and code not in (0, 1):
            raise RemoteJobTransportError(
                f"no answer from the remote about the workspace (exit status {code}), so whether it was "
                "built is unknown. No job was submitted: it is safe to start again")
        if code != 0:
            # The receiver refuses with 1; any other status is not its answer.
            failure = _materialization_failure(getattr(result, "stdout", "")) if code == 1 else None
            if failure is not None:
                message, retryable, detail = failure
                if repaired:
                    message += " (an ownership repair was attempted and did not clear it)"
                    detail["ownership_repair_attempted"] = 1
                busy = _workspace_busy_error(
                    f"remote workspace preparation failed: {message}", detail)
                if busy is not None:
                    raise busy
                raise RemoteJobTransportError(
                    f"remote workspace preparation failed: {message}",
                    retryable=retryable, detail=detail)
            detail = "\n".join(part.strip() for part in (
                getattr(result, "stderr", ""), getattr(result, "stdout", ""),
            ) if part.strip())
            detail = _safe_remote_detail(detail, limit=4096)
            raise RemoteJobTransportError(
                "remote workspace preparation failed" + (f": {detail}" if detail else ""))
        if payload is not None:
            try:
                staged_source.record_measurement(source_proof, result.stdout)
            except ValueError as error:
                raise RemoteJobTransportError(f"remote workspace preparation failed: {error}") from None
        return workspace_path

    @staticmethod
    def _validate_deployment(deployed: object) -> None:
        if not isinstance(deployed, dict):
            raise RemoteJobTransportError("remote deployment did not return checkout metadata")
        for key in ("target_path", "identity"):
            value = deployed.get(key)
            if not isinstance(value, str) or not value.strip():
                raise RemoteJobTransportError(f"remote deployment metadata is missing {key}")
        try:
            deployed_source(deployed)
        except ValueError:
            raise RemoteJobTransportError('remote deployment source metadata is inconsistent', retryable=False) from None
        if (not isinstance(deployed.get('content_digest'), str)
                or re.fullmatch(r'sha256:[0-9a-f]{64}', deployed['content_digest']) is None):
            raise RemoteJobTransportError('remote deployment lacks measured source content', retryable=False)
        if (not isinstance(deployed.get('commit'), str)
                or re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', deployed['commit']) is None):
            raise RemoteJobTransportError('remote deployment lacks an exact source commit', retryable=False)

    def _submit_deployed(self, remote: dict, deployed: dict | None, submission, *,
                         pinned_commit: str | None = None, deadline: float | None = None) -> dict:
        # Stable request ID lets the remote durable repository replay an uncertain
        # SSH submission safely after a control-plane timeout.
        if deployed is None:
            from sandbox.application.server_cli import (
                KIND, NO_SOURCE_DIR, NO_SOURCE_DIR_EXIT, NO_SOURCE_JOB_ARGS, admission_time_left,
                no_source_job_dir)
            # A server CLI command runs in the folder of `sb host ... --here`. It
            # writes nothing there, so any number of jobs may share it. Any other
            # command may write files, so each project has its own folder.
            folder = (NO_SOURCE_DIR if submission.kind == KIND
                      else no_source_job_dir(submission.project_identity))
            admission_time_left(deadline, 30)
            budget = ({"deadline": deadline} if deadline is not None
                      and self._accepts_keyword(self.remote_sb_path, "deadline") else {})
            try:
                sb_path = self.remote_sb_path(remote, **budget)
            except Exception as exc:
                exc.server_cli_not_submitted = True
                exc.server_cli_failed_step = "here_folder"
                raise
            home = PurePosixPath(sb_path).parent.parent
            workspace_path = str(home / folder)
            if submission.kind != KIND:
                from sandbox.resources.storage_floor import remote_storage_floor_check
                floor = remote_storage_floor_check(remote, str(home / "deploy-src" / "no-source"))
                if floor is not None and floor["ok"] is not True:
                    raise RemoteJobStorageFloorError(floor)
            expected_source = deployed_source(dict(
                identity="sha256:" + hashlib.sha256(workspace_path.encode()).hexdigest()))
            source_args = list(NO_SOURCE_JOB_ARGS)
            if submission.kind != KIND or submission.argv[:3] == ("host", "follow", "kick"):
                # A command job is listed with its project's other jobs. A kick
                # shares the request namespace with clients that stage the tiny
                # control checkout: a legacy request can conflict but cannot
                # admit a second kick under the same identity.
                source_args += ["--project-identity", submission.project_identity]
        else:
            expected_source = deployed_source(deployed)
            if pinned_commit is not None and (expected_source['commit'] != pinned_commit
                                              or source_has_changes(expected_source['dirty_digest'])):
                # The tree was checked before staging; HEAD may have moved or the
                # tree gone dirty since. Refuse before any workspace or job write.
                staged = expected_source['commit']
                raise source_commit_changed_during_staging(
                    pinned_commit, staged if staged != pinned_commit else None)
            self._lap('workspace')
            try:
                workspace_path = self._prepare_workspace_waiting(
                    remote, deployed["target_path"], submission.workspace_label, source_proof=deployed,
                    request_id=submission.request_id, project_identity=submission.project_identity)
                self._validate_deployment(deployed)
            except Exception as exc:
                # The job is submitted only after this: this attempt ran nothing.
                exc.server_cli_not_submitted = True
                exc.server_cli_failed_step = "workspace"
                raise
            expected_source = deployed_source(deployed)
            source_args = ["--materialization-source-root", deployed["target_path"],
                           "--project-identity", submission.project_identity]
        args = ["job-start", "--local", "--project-dir", workspace_path,
                "--kind", submission.kind, *source_args,
                "--workspace", submission.workspace_label, "--timeout", str(submission.deadline_seconds),
                "--cwd-relative", submission.cwd_relative,
                "--output-profile", submission.output_profile, "--profile", submission.execution_profile,
                "--source-identity", expected_source["identity"]]
        if deployed is not None:
            args += ['--source-content-digest', deployed['content_digest']]
        policy = {
            "execution_profile": submission.execution_profile,
            "deadline_seconds": submission.deadline_seconds,
            "deadline_source": submission.deadline_source,
            "deadline_reminder": submission.deadline_reminder,
            "stall_seconds": submission.stall_seconds,
            "cancel_grace_seconds": submission.cancel_grace_seconds,
            "cancel_on_stall": submission.cancel_on_stall,
            "cleanup_policy": submission.cleanup_policy,
            "provenance": dict(submission.execution_policy_provenance or {}),
        }
        if submission.kind == 'server-cli':
            # Version1 execution policy has a closed six-key provenance shape.
            # Target/alias binding travels through explicit validated server
            # flags and is added to the canonical retained submission there.
            policy['provenance'] = {key: value for key, value in policy['provenance'].items()
                                    if not key.startswith('server_cli.')}
        encoded_policy = base64.b64encode(json.dumps(policy, sort_keys=True, separators=(",", ":")).encode()).decode()
        args += ["--execution-policy-json", encoded_policy]
        # The deployed checkout is the source of truth for detached execution.
        # Never let a caller's pre-deploy metadata overwrite the exact tree
        # identity that was just staged on the controller.
        if expected_source['commit'] is not None:
            args += ["--source-commit", expected_source['commit']]
        if expected_source['dirty_digest'] is not None:
            args += ["--source-dirty-digest", expected_source['dirty_digest']]
        if submission.request_id:
            args += ["--request-id", submission.request_id]
        argv = list(submission.argv)
        if submission.kind == 'server-cli':
            provenance = submission.execution_policy_provenance or {}
            args += ['--server-cli', '--server-cli-target', provenance['server_cli.target_identity'],
                     '--server-cli-revision', provenance['server_cli.runtime_revision'],
                     '--server-cli-marker', provenance['server_cli.ownership_marker'],
                     '--server-cli-origin', provenance['server_cli.remote_name'],
                     '--server-cli-target-metadata', provenance['server_cli.target_metadata']]
        elif submission.kind in ("runtime-exec", "wordpress-exec"):
            # Generic Compose commands belong in the selected remote project
            # instance, not in the VPS host environment.  The outer durable
            # job owns all output and deadline handling while this controller
            # ensures the deployed instance and performs the explicit argv
            # execution in its declared public service.
            sb = self.remote_sb_path(remote)
            # The workspace's default instance, named the same way on every
            # step: its root and label, never an ambient SANDBOX_INSTANCE or
            # SANDBOX_LABEL. The remote admission locks the same pair
            # (exec_reaper.row_lock_key: the job's project root, default label).
            unselected = ["env", "-u", "SANDBOX_INSTANCE", "-u", "SANDBOX_LABEL"]
            config, selected = [], unselected
            if submission.config_file is not None:
                config = ["--config-file", submission.config_file]
                # A variable, not a flag: an older remote ignores it, and its
                # instance still has the limits of this config from `ensure`.
                selected = [*unselected, f"{EXEC_CONFIG_FILE_ENV}={submission.config_file}"]
            controller = " && ".join((
                f"cd {shlex.quote(workspace_path)}",
                # The deployed project can itself be remote-first.  This
                # controller is already running on its selected VPS, so it
                # must explicitly select the co-located runtime rather than
                # recursively submit another remote job from inside the
                # durable job supervisor.
                shlex.join([*unselected, sb, "ensure", "--local", "--json",
                            "--project-dir", workspace_path, *config]),
                # This controller already runs on the selected VPS. Explicitly
                # select that host's local runtime so a remote-first project
                # policy cannot recursively submit to the same named remote.
                with_ownership_repair(
                    shlex.join([*selected, sb, "exec", "--local", "--in-instance",
                                "--project-dir", workspace_path, "--label", "default",
                                "--timeout", str(submission.deadline_seconds), "--", *argv]),
                    sb, workspace_path),
            ))
            argv = ["sh", "-lc", controller]
        elif argv[:1] == ["sb"] and deployed is None:
            argv[0] = sb_path  # Not on the server's PATH; there is no project to prepare.
        elif argv[:1] == ["sb"]:
            # Test, E2E, and compatibility coordinators deliberately invoke
            # the co-located CLI with an explicit local target.  The staged
            # runtime is not assumed to be on the VPS PATH.  They also need
            # an instance in their freshly deployed workspace before the
            # nested command can inspect or exercise the project — except
            # local unit-test mode, which provisions its own instance and
            # tolerates unactivated plugins (feedback 3bf0061f).
            unit_test = _is_local_unit_test_command(argv)
            sb = self.remote_sb_path(remote)
            argv[0] = sb
            steps = [f"cd {shlex.quote(workspace_path)}"]
            if not unit_test:
                steps.append(shlex.join([sb, "ensure", "--local", "--json"]))
            steps.append(with_ownership_repair(shlex.join(argv), sb, workspace_path))
            controller = " && ".join(steps)
            argv = ["sh", "-lc", controller]
        _require_argv_size(argv)  # The wrapped command can be longer than the one checked before.
        args += ["--json", "--", *argv]
        unknown = {'acceptance': 'unknown', 'request_id': submission.request_id}
        self._lap('job_submit')
        make_folder = (f"mkdir -p -m 700 {shlex.quote(workspace_path)} || exit {NO_SOURCE_DIR_EXIT}; "
                       if deployed is None else "")
        command = (shlex.join([sb_path, *args]) if deployed is None else
                   self._remote_command(remote, args))
        if deployed is None:
            admission_time_left(deadline, 30)
        budget = {} if deadline is None else {"deadline": deadline}
        from sandbox.transports import lost_job_answer
        from sandbox.application.job_wait import claim_own_request_id
        own_id = claim_own_request_id(submission.request_id)

        def recover(error, *, refused=False):
            """The accepted job's receipt after one read-only lookup, else raise ``error``."""
            return lost_job_answer.recover(
                self, remote, submission, argv, expected_source, error, refused=refused, own_id=own_id,
                workspace_path=workspace_path, deployed=deployed)

        result = lost = None
        try:
            result = self._run(remote, make_folder + command, timeout=30, **budget)
        except RemoteSshTimeout as exc:
            lost = RemoteSshTimeout(str(exc), retryable=False, detail=unknown)
        except RemoteJobTransportError:
            lost = RemoteJobTransportError('remote job acceptance response is unavailable',
                retryable=False, detail=unknown)
        if lost is not None:
            payload = recover(lost)
        else:
            payload = _last_json(getattr(result, "stdout", ""))
            code = getattr(result, "returncode", 1)
            if deployed is None and not payload and code == NO_SOURCE_DIR_EXIT:
                refused = RemoteJobTransportError(
                    "the server could not create its folder for commands without a source")
                refused.server_cli_not_submitted = True
                refused.server_cli_failed_step = "here_folder"
                raise refused
            if code != 0 or not payload or payload.get("ok") is not True:
                payload = recover(RemoteJobTransportError(
                    f"remote job acceptance failed: {_error_detail(payload, result)}",
                    retryable=False, detail=unknown),
                    refused=lost_job_answer.is_refusal(payload, code))
        try:
            _require_submission_ack(payload, expected_policy={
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
            require_retained_acceptance(payload, request_id=submission.request_id, source=expected_source)
        except ValueError as exc:
            lost = RemoteJobTransportError(f"remote job acceptance failed: {exc}", retryable=False,
                detail={'acceptance': 'unknown', 'request_id': submission.request_id})
            lost.__cause__ = exc
            payload = recover(lost)
        return {**payload, "target": {"kind": "remote", "remote": submission.remote_name,
                                        "workspace": submission.workspace_label},
                "deadline": payload.get("deadline", {"seconds": submission.deadline_seconds,
                                                       "source": submission.deadline_source}),
                "workspace_path": workspace_path}

    def read_output(self, remote_name: str, job_id: str, *, stream: str = "combined",
                    cursor: str | None = None, offset: int | None = None,
                    tail_bytes: int | None = None, lines: int | None = None,
                    since: str | None = None,
                    max_bytes: int = 65536, wait_seconds: int = 0,
                    encoding: str = "utf8", profile: str = "full",
                    budget_seconds: float | None = None) -> dict:
        deadline = None if budget_seconds is None else time.monotonic() + budget_seconds
        max_bytes = normalize_output_page_bytes(max_bytes)
        wait_seconds = normalize_output_wait_seconds(wait_seconds)
        remote = self._read_remote(remote_name, deadline)
        if not isinstance(remote, dict):
            raise RemoteJobTransportError("unknown remote")
        args = ["job-output", job_id, "--stream", stream,
                "--max-bytes", str(max_bytes), "--encoding", encoding]
        # The default full page is understood by controllers that predate
        # declarative presentation profiles. Omit it for reconnectability
        # across an independently provisioned controller; named profiles are
        # still explicit and require a current controller.
        if profile != "full":
            args += ["--profile", profile]
        args.append("--json")
        if cursor:
            args += ["--cursor", cursor]
        if offset is not None:
            args += ["--offset", str(offset)]
        if tail_bytes is not None:
            args += ["--tail-bytes", str(tail_bytes)]
        if lines is not None:
            args += ["--lines", str(lines)]
        if since is not None:
            args += ["--since", since]
        # The remote job-output command performs the bounded wait against its
        # retained output. SSH carries only the resulting page, never child IO.
        if wait_seconds:
            args += ["--wait-seconds", str(wait_seconds)]
        result = self._read(remote, args, timeout=25, deadline=deadline)
        payload = _last_json(getattr(result, "stdout", ""), log_field="data")
        if getattr(result, "returncode", 1) != 0 or not payload or payload.get("ok") is not True:
            raise RemoteJobTransportError(
                f"remote output read failed: {_error_detail(payload, result)}")
        if payload.get("job_id") != job_id or payload.get("stream") != stream:
            raise RemoteJobTransportError("remote output response does not match the requested job and stream")
        return payload

    def control(self, remote_name: str, argv: list[str], *, timeout: int = 25,
                deadline: float | None = None) -> dict:
        """Invoke a bounded JSON-only remote job control operation."""
        from sandbox.jobs import digest
        remote = self._read_remote(remote_name, deadline)
        if not isinstance(remote, dict) or not remote.get("provisioned"):
            raise RemoteNotRegistered("unknown or unprovisioned remote")
        command = [*argv, "--json"]
        if argv and argv[0] in READ_ONLY_CONTROLS:
            result = self._read(remote, command, timeout=timeout, deadline=deadline)
        else:
            try:
                result = self._run(remote, self._remote_command(remote, command), timeout=timeout)
            except RemoteSshTimeout as exc:
                exc.retryable = False
                raise
        payload = _last_json(getattr(result, "stdout", ""), log_field=digest.FIELD)
        if (len(argv) >= 2 and argv[0] == "job-metrics" and getattr(result, "returncode", 1) == 1
                and payload is not None and payload.get("ok") is False
                and payload.get("job_id") == argv[1]):
            from sandbox.jobs import metrics
            code, reason = payload.get("code"), payload.get("reason")
            if code == "metrics_unavailable" and isinstance(reason, str) and reason in metrics.UNAVAILABLE:
                return metrics.unavailable(argv[1], reason)
            if code == "job_not_found":
                return metrics.job_not_found(argv[1])
        if getattr(result, "returncode", 1) != 0 or not payload or not _control_succeeded(payload):
            error = RemoteJobTransportError(
                f"remote job control operation failed: {_error_detail(payload, result)}")
            code = (payload or {}).get("code")
            if isinstance(code, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,63}", code):
                error.remote_code = code
                error.settled = code == "job_not_found"
                reason = (payload or {}).get("reason")
                if isinstance(reason, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,63}", reason):
                    error.remote_reason = reason
                    locator = (payload or {}).get("locator")
                    if isinstance(locator, str) and 0 < len(locator) <= 255:
                        error.remote_locator = locator
            elif getattr(result, "returncode", None) == 255 and not payload:
                error.connection_failed = True
            raise error
        return payload

    def probe_contract(self, remote_name: str, argv: list[str], contract: str, *,
                       timeout: int = 30) -> bool:
        """True when the remote's installed sb prints ``contract`` for ``argv``.

        False only when that sb predates the probe: argparse rejects the flag
        (exit 2, ``unrecognized arguments``). An SSH failure, a timeout or any
        other answer raises the transport error, so a caller never mistakes an
        unreachable remote for an outdated one.
        """
        remote = self.remote_lookup(remote_name)
        if not isinstance(remote, dict):
            raise RemoteJobTransportError("unknown remote")
        result = self._run(remote, self._remote_command(remote, argv), timeout=timeout)
        code = getattr(result, "returncode", 1)
        if code == 0 and (getattr(result, "stdout", "") or "").strip() == contract:
            return True
        if code == 2 and "unrecognized arguments" in (getattr(result, "stderr", "") or ""):
            return False
        if code == 255:
            raise RemoteJobTransportError("ssh to the remote failed (exit 255)")
        raise RemoteJobTransportError(f"remote contract probe failed (exit {code})")

    def status(self, remote_name: str, job_id: str, *, timeout: int = 25,
               budget_seconds: float | None = None) -> dict:
        try:
            budget = ({} if budget_seconds is None else
                      {"deadline": time.monotonic() + min(timeout, budget_seconds)})
            result = self.control(remote_name, ["job-status", job_id], timeout=timeout, **budget)
            result["target"] = {"kind": "remote", "remote": remote_name,
                                "workspace": result.get("workspace_label")}
            return result
        except RemoteJobTransportError as exc:
            # Preserve the legacy lifecycle/health fields while carrying the
            # bounded typed envelope through status callers. This distinguishes
            # an unobservable job from terminal success without exposing raw
            # SSH/controller diagnostics.
            payload = exc.to_payload(remote=remote_name, operation="job-status")
            payload.update({
                "job_id": job_id,
                "lifecycle": "unknown",
                "health": "unreachable",
            })
            from sandbox.application.job_wait import mark_settled
            return mark_settled(payload, exc)

    def list(self, remote_name: str, *, limit: int = 50, project_dir: str | None = None,
             project_identity: str | None = None, workspace: str | None = None,
             active_only: bool = False, lifecycle: str | None = None,
             kind: str | None = None, cursor_job_id: str | None = None) -> dict:
        args = ["job-list", "--limit", str(limit)]
        # `job-list` is already running on the selected controller. Passing
        # `--local` made the remote parser reject the request, while a client
        # checkout path is not meaningful on that host. Use the canonical
        # project identity filter instead; callers may supply a resolved identity
        # directly or retain the path-derived identity for local parity.
        if project_identity:
            args += ["--project-identity", project_identity]
        elif project_dir:
            import hashlib
            from pathlib import Path
            identity = hashlib.sha256(
                str(Path(project_dir).expanduser().resolve()).encode()).hexdigest()
            args += ["--project-identity", identity]
        if workspace:
            args += ["--workspace", workspace]
        if active_only:
            args.append("--active-only")
        if lifecycle:
            args += ["--lifecycle", lifecycle]
        category = kind
        if category:
            args += ["--kind", category]
        if cursor_job_id:
            args += ["--cursor-job-id", cursor_job_id]
        try:
            return _decode_job_page(self.control(remote_name, args))
        except ValueError as exc:
            raise RemoteJobTransportError(str(exc)) from exc

    def cancel(self, remote_name: str, job_id: str, *, force: bool = False) -> dict:
        args = ["job-cancel", job_id]
        if force: args.append("--force")
        terminal = None
        try:
            return self.control(remote_name, args)
        except RemoteJobTransportError as exc:
            # The remote answered with its typed refusal for a finished job;
            # keep that outcome instead of a generic transport failure.
            if exc.remote_code != "already_terminal":
                raise
            terminal = RemoteJobAlreadyTerminal("job already finished; nothing to cancel")
        raise terminal

    def metrics(self, remote_name: str, job_id: str, *, limit: int = 500) -> dict:
        result = self.control(remote_name, ["job-metrics", job_id, "--limit", str(limit)])
        if result.get("ok") is False:
            return result
        if (result.get("ok") is not True or result.get("job_id") != job_id
                or not isinstance(result.get("samples"), list)
                or any(not isinstance(sample, dict) for sample in result["samples"])):
            raise RemoteJobTransportError("invalid job-metrics response")
        # Older hosts report an empty file as a successful read.
        if not result["samples"]:
            from sandbox.jobs.metrics import unavailable
            return unavailable(job_id, "pending")
        return result

    def artifacts(self, remote_name: str, job_id: str) -> dict:
        return self.control(remote_name, ["job-artifacts", job_id])

    def artifact_get(self, remote_name: str, job_id: str, artifact_id: str, *,
                     offset: int = 0, max_bytes: int = 1_048_576) -> dict:
        return self.control(remote_name, ["job-artifact-get", job_id, artifact_id,
                                          "--offset", str(offset), "--max-bytes", str(max_bytes)])

    def artifact_file_chunk(self, remote_name: str, job_id: str, artifact_id: str, *,
                            offset: int, max_bytes: int, size_bytes: int, sha256: str) -> bytes:
        """Read opaque bytes for the verified file download, without exposing the reply."""
        from sandbox.transports.artifact_transfer import (
            ArtifactTransferError, REMOTE_ARTIFACT_PAGE_BYTES, decode_artifact_page,
        )

        remote = self.remote_lookup(remote_name)
        if not isinstance(remote, dict) or not remote.get("provisioned"):
            raise RemoteJobTransportError("unknown or unprovisioned remote")
        page_bytes = min(max_bytes, REMOTE_ARTIFACT_PAGE_BYTES)
        result = self._read(remote, ["job-artifact-get", job_id, artifact_id, "--offset", str(offset),
                                     "--max-bytes", str(page_bytes), "--json"], timeout=25)
        if getattr(result, "returncode", 1) != 0:
            raise RemoteJobTransportError("remote artifact chunk read failed")
        try:
            return decode_artifact_page(getattr(result, "stdout", ""), job_id=job_id,
                                        artifact_id=artifact_id, offset=offset, max_bytes=page_bytes,
                                        size_bytes=size_bytes, sha256=sha256)
        except ArtifactTransferError as exc:
            raise RemoteJobTransportError(str(exc)) from None

    def retry(self, remote_name: str, job_id: str, *, request_id: str | None = None) -> dict:
        args = ["job-retry", job_id]
        if request_id: args += ["--request-id", request_id]
        return self.control(remote_name, args)

    def cleanup(self, remote_name: str, job_id: str, *, logs: bool = True,
                artifacts: bool = True, metrics: bool = True) -> dict:
        args = ["job-cleanup", job_id, "--yes"]
        for flag, enabled in (("--logs", logs), ("--artifacts", artifacts), ("--metrics", metrics)):
            if enabled: args.append(flag)
        return self.control(remote_name, args)
