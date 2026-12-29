"""Normal joined host exec, using one retained server job and bounded results.

The SDK owns authenticated metadata selection, original stdin admission and
receipt/result validation. Nothing here stages controller source or consults
controller hosting history. v1 carries the existing redacted UTF-8 capture.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
import re
import secrets
import subprocess
import sys
import time

from sandbox.hosting import host_exec


# One more try of the read-only steps before submission, within this much time.
PREPARE_SECONDS = 60
PREPARE_RETRY_WAIT = 1
# A finished job whose kept output reads as unusable this often will not change.
UNUSABLE_READS = 3

# How long one result read lets the server wait for the job to print its result.
# A job that ends without printing (a full job queue) is noticed after this.
RESULT_WAIT_SECONDS = 10


def _handle(receipt, request_id):
    result = {"request_id": request_id}
    if isinstance(receipt, dict):
        job_id = receipt.get("job_id")
        if isinstance(job_id, str) and re.fullmatch(r"[0-9a-f]{32}", job_id):
            result["job_id"] = job_id
    return result


# Exit 2 for a request outside the documented bounds, as for other usage errors.
_REQUEST_REFUSALS = frozenset({"host_exec_argv_invalid", "host_exec_argv_too_large",
    "host_exec_argv_unsafe", "host_exec_stdin_too_large"})


# Targeted hints for the bounded ``reason`` a newer server adds to a target
# refusal. Fixed text; ``{file}`` is only ever a validated project-relative path.
REASON_HINTS = {
    "store_truncated": "the server's lifetime store could only be read in part (too many or unreadable "
        "records); check sb host stack list --remote NAME and destroy stale targets, then retry",
    "lifetime_record_ambiguous": "more than one lifetime record matches this selector; select the target "
        "with --target PROJECT/ENVIRONMENT, then retry",
    "lifetime_record_mismatch": "the lifetime record names a different Compose project than this target; "
        "re-apply the target to rewrite it, then retry",
    "lifetime_record_invalid": "the server's lifetime record for this target is unreadable or invalid and "
        "stays protected; inspect it with sb host stack list --remote NAME before re-applying",
    "lifetime_not_active": "the target is being reaped or is not active; check "
        "sb host status --remote NAME before retrying",
    "summary_missing": "the server has no apply summary for this target; run a succeeded apply of its "
        "current commit, then retry",
    "summary_ambiguous": "the server holds more than one apply summary for this target; check "
        "sb host status --remote NAME",
    "summary_lifetime_mismatch": "the last apply summary and the lifetime record disagree on commit, slug "
        "or ports; re-apply the current commit, then retry",
    "last_apply_not_succeeded": "the last apply did not succeed; check sb host status --remote NAME, then re-apply",
    "recovery_repo_unreadable": "the server's hosting recovery state has an unreadable partition; run "
        "recovery diagnostics on the host before retrying",
    "recovery_record_invalid": "a hosting recovery record for this target is malformed; run recovery "
        "diagnostics on the host before retrying",
    "recovery_operation_active": "a recovery or apply operation holds this target; wait for it to "
        "finish, check sb host status --remote NAME, then retry",
    "source_checkout_missing": "the deployed source checkout for this project is missing or not a plain "
        "directory on the server; re-apply the target",
    "source_checkout_unreadable": "git could not read the deployed source checkout on the server; "
        "re-apply the target",
    "source_revision_mismatch": "the deployed source checkout is at a different commit than the last "
        "apply; re-apply the current commit",
    "containers_missing": "no running container carries this target's Compose project; re-apply the "
        "target, then check sb host status --remote NAME",
    "containers_unsettled": "the target's containers kept changing during the read; wait for restarts "
        "to settle, then retry",
    "container_inspect_failed": "listing or inspecting the target's containers failed on the server; "
        "check sb host status --remote NAME, then retry",
    "container_label_mismatch": "a running container's Compose labels do not match this target; "
        "re-apply so Compose recreates it",
    "container_duplicate_service": "two running containers claim the same service and index; re-apply "
        "so Compose recreates them",
    "compose_files_mismatch": "the running containers were started from a different Compose file set "
        "than this target's; re-apply the target",
    "compose_override_missing": "the server's generated Compose override for this target is missing or "
        "replaced; re-apply the target",
    "compose_file_outside_source": "a Compose file of the running stack is outside the deployed source "
        "or not .yml, .yaml or .json; re-apply the target",
    "compose_file_missing": "{file} is missing from the deployed source or is a symlink; re-apply the target",
    "compose_file_uncommitted": "{file} is not in the deployed commit; commit and push it, then re-apply",
    "compose_file_drift": "{file} on the server differs from the deployed commit; re-apply to restore "
        "it, or commit the change and re-apply",
    "probe_failed": "a bounded read on the server failed or returned too much output; retry, and check "
        "sb remote service status NAME if it repeats",
    "observation_interrupted": "the server read ran out of time or its installed runtime changed; retry",
    "selection_changed": "the target's server records changed after it was selected; retry",
    "selector_changed": "the target changed since it was selected; retry",
    "evidence_invalid": "the server's records for this target are inconsistent; check sb host status "
        "--remote NAME",
}


def _reason_hint(args, reason, locator):
    """The targeted hint for a validated ``reason``; ``lifetime_record_missing`` keeps the selector split."""
    if reason == "lifetime_record_missing":
        if getattr(args, "name", None):
            return ("the server has no lifetime record for this stack; run sb host stack up for it, "
                    "check sb host stack list --remote NAME, then retry")
        return ("the server has no lifetime record for this target; classify it with sb host classify "
                "--remote NAME --target PROJECT/ENVIRONMENT --lifetime <hosted|temporary> --confirm, "
                "then retry")
    return REASON_HINTS[reason].format(file=("Compose file " + locator) if locator else "A Compose file")


def _limits(args):
    return {"argv_kib": host_exec.SERVER_ARGV_MAX_BYTES // 1024, "argv_items": host_exec.SERVER_ARGV_MAX_ITEMS,
            "stdin_mib": host_exec.SERVER_STDIN_MAX_BYTES >> 20,
            "intake": host_exec.SERVER_STDIN_INTAKE_SECONDS,
            "first_byte": getattr(args, "exec_stdin_wait", None) or host_exec.STDIN_FIRST_BYTE_SECONDS}


def _named(args, text, receipt):
    """A command template with this request's own remote and job in it."""
    job_id = _handle(receipt, None).get("job_id")
    text = re.sub(r"\bNAME\b", str(getattr(args, "remote", None) or "NAME"), text)
    return text.replace("JOB_ID", job_id) if job_id else text


def _usage_problem(args):
    """What exactly is wrong with this host exec request, or None."""
    if not getattr(args, "exec_argv", None):
        return "it has no command; put it last, after --, e.g. -- sh -c 'id -u'"
    if not getattr(args, "service", None):
        return "--service is missing"
    target, name = getattr(args, "target", None), getattr(args, "name", None)
    if bool(target) == bool(name):
        return ("--target and --name cannot be combined" if target else
                "pass --name STACK or --target PROJECT/ENVIRONMENT")
    if getattr(args, "tailnet_hostname", None) is not None:
        return "--tailnet-hostname does not apply to host exec"
    if getattr(args, "image_action", None) is not None:
        return "an extra word comes before --; put the whole command after --"
    return None


# What the server's ledger showed after a lost receipt.
_LOOKUPS = {
    "no_match": "the server's 50 newest exec jobs do not include this request, so it was probably not accepted",
    "ambiguous": "the server lists this request ID more than once",
    "mismatch": "the server's job with this request ID was started by a different request",
    "failed": "the server's job list could not be read either",
}


def _artifact_commands(job_id):
    from sandbox.application.server_cli_capture import artifact_id
    return " or ".join(f"sb job-artifact-get JOB_ID {artifact_id(job_id, stream)} --remote NAME "
                       f"--output-file {stream}.bin" for stream in ("stdout", "stderr"))


def _explain(payload, error, hint):
    """Add the step, the cause and the next command that ``error`` stands for."""
    from sandbox.application.server_cli_exec_cause import CAUSES, failure_cause
    key = failure_cause(error)
    payload["cause"] = key
    if getattr(error, "exec_step", None):
        payload["step"] = error.exec_step
    if key in {"unexpected", "local_error"}:
        payload["error_type"] = type(error).__name__
    text = CAUSES[key].text + (f" ({payload['error_type']})" if "error_type" in payload else "")
    where = f" at the {payload['step']} step" if "step" in payload else ""
    payload["error"] += f" Cause{where}: {text}."
    lookup = _LOOKUPS.get(getattr(error, "lookup", None))
    if lookup:
        payload["error"] += f" After that, {lookup}."
    lifecycle = getattr(error, "lifecycle", None)
    if lifecycle:
        payload["job_lifecycle"] = lifecycle
        payload["error"] += f" The job itself ended as {lifecycle}."
    # Once a request may have been accepted, the next step is to read it, never to retry.
    return CAUSES[key].hint.format(remote="NAME") if payload["acceptance"] == "not_accepted" else hint


def _fail(args, code, request_id, *, acceptance, receipt=None, exit_code=1, reason=None, locator=None,
          silent_stdin=False, error=None, detail=None, stream=None, services=None):
    """Report one refusal or lost result and exit. ``error`` names the cause, ``detail`` replaces the text."""
    from sandbox.application.server_cli_exec import TARGET_REASON_CODES, target_reason
    limits = _limits(args)
    reason, locator = target_reason(reason, locator) if code in TARGET_REASON_CODES else (None, None)
    messages = {
        "server_cli_exec_unavailable": "Server exec is unavailable; no controller fallback was attempted.",
        "server_cli_exec_refused": "The server refused before accepting a job; nothing ran. It named no "
            "cause: its runtime is older than named refusals, or its installed service record could not be "
            "read, as during a migrate.",
        "host_exec_argv_invalid": "The command after -- is not a valid argv; nothing was submitted.",
        "host_exec_argv_too_large": "The command after -- is over {argv_kib} KiB or {argv_items} arguments, "
            "or too long once quoted for the remote shell; nothing was submitted.".format(**limits),
        "host_exec_argv_unsafe": "The command after -- carries a secret-shaped value; nothing was submitted.",
        "host_exec_stdin_too_large": "stdin is over {stdin_mib} MiB; nothing was submitted.".format(**limits),
        "host_exec_stdin_timeout": "stdin did not reach end of input within {intake} seconds; "
            "nothing was submitted.".format(**limits),
        "host_exec_stdin_unavailable": "stdin could not be read or held; nothing was submitted.",
        "host_exec_stdin_mismatch": "The server received different stdin than was sent; nothing was accepted.",
        "host_exec_unknown_service": "The target has no running first container for --service; "
            "nothing was submitted.",
        "server_cli_exec_request_invalid": "The server refused the exec request as invalid; nothing was accepted.",
        "server_cli_exec_capability_unavailable": "The server's installed runtime does not offer this exec "
            "contract; nothing was submitted and no controller fallback was attempted.",
        "server_cli_exec_identity_changed": "The server's installed owner changed during the request; "
            "nothing was accepted.",
        "server_cli_exec_deadline_expired": "The --timeout ran out before the server accepted the job; "
            "nothing ran.",
        "server_cli_exec_target_unavailable": "The server could not read this target's records; "
            "nothing was accepted.",
        "server_cli_exec_target_changed": "The target's server records kept changing while the request "
            "was sent, so the server accepted nothing; nothing ran.",
        "server_cli_exec_acceptance_unknown": "The request was sent, but no usable receipt came back: the command "
            "may have run or may still run. It was not sent again.",
        "server_cli_exec_observation_unavailable": "The server accepted the job, but its result could not be read "
            "here. The command may have run.",
        "host_exec_interrupted": "Interrupted before anything was submitted; nothing ran.",
        "host_exec_output_write_failed": "The command finished, but its output could not be written here.",
        "host_exec_usage": "Host exec requires a service, one target or name, and a command after --.",
        "host_server_target_evidence_unavailable": "The server's records for this target are missing "
            "or stale, such as no lifetime record; no controller fallback was attempted.",
        "host_target_busy": "The server target is busy or its last apply did not succeed; "
            "no controller fallback was attempted.",
        "host_target_invalid": "The server refused the target selector; no controller fallback was attempted.",
        "host_target_unverified": "The target's last apply ran but its delivery was not verified; "
            "no controller fallback was attempted.",
    }
    if silent_stdin:
        messages["host_exec_stdin_timeout"] = (
            "stdin is open but sent nothing within {first_byte} seconds; nothing was submitted.".format(**limits))
    hints = {
        "host_server_target_evidence_unavailable":
            "an unclassified target needs sb host classify --remote NAME --target PROJECT/ENVIRONMENT "
            "--lifetime <hosted|temporary> --confirm; a classified target needs a succeeded apply "
            "of its current commit; then retry",
        "host_target_busy": "the target is being applied or reaped, or its last apply did not succeed; "
            "check sb host status --remote NAME before retrying",
        "host_target_invalid": "check --target, --name and --environment",
        "host_target_unverified": "check sb host status --remote NAME; if no runtime revision is declared, set "
            "deploy.derived_environment APP_SOURCE_REVISION: pushed_commit_sha in the hosting manifest "
            "(a stack's template), forward it on every service, then re-apply",
        "server_cli_exec_observation_unavailable":
            "read its state with sb job-status JOB_ID --remote NAME --wait, and its output with "
            + _artifact_commands(_handle(receipt, None).get("job_id", "")) + "; do not run it again before that",
        "host_exec_output_write_failed": "read the output with "
            + _artifact_commands(_handle(receipt, None).get("job_id", "")) + "; do not run it again for that",
        "server_cli_exec_acceptance_unknown":
            "before running it again, look for request_id " + str(request_id) + " in "
            "sb job-list --remote NAME --kind server-cli --workspace server-exec --json; if it is there, read its result with "
            "sb job-status JOB_ID --remote NAME --wait",
        "host_exec_argv_too_large": "pass large input on stdin (up to {stdin_mib} MiB), e.g. "
            "sb host exec ... -- sh -c 'cat > /tmp/in' < FILE".format(**limits),
        "host_exec_argv_unsafe": "pass secret values on stdin, never in the command line",
        "host_exec_stdin_too_large": "split the input, or copy it in parts on stdin",
        "host_exec_stdin_timeout": "if the command needs no input, add -n before the command (or "
            "</dev/null at the end of the sb line); otherwise "
            + ("give a slow producer, such as another sb host exec, more time with "
               "--stdin-wait SECONDS (at most {intake})".format(**limits)
               if silent_stdin
               else "close the pipe that feeds it"),
        "host_exec_unknown_service": "check --service against sb host status --remote NAME",
        "server_cli_exec_capability_unavailable": "check sb remote service status NAME; the server "
            "runtime may need sb remote service migrate NAME --confirm",
        "server_cli_exec_deadline_expired": "raise --timeout, then retry",
        "server_cli_exec_target_changed": "retry; if it repeats, check sb host status --remote NAME for an apply, "
            "TTL or share activity on this target",
        "server_cli_exec_refused": "retry; if it repeats, check sb host status --remote NAME and sb remote service "
            "status NAME",
    }
    if getattr(args, "name", None):
        # Stacks get their lifetime record from sb host stack up, never classify.
        hints["host_server_target_evidence_unavailable"] = (
            "a stack needs a succeeded sb host stack up of its current commit on this server; "
            "check sb host stack list --remote NAME, then retry")
    payload = {"ok": False, "code": code, "acceptance": acceptance,
               "error": detail or messages[code], **_handle(receipt, request_id)}
    hint = hints.get(code)
    if error is not None:
        hint = _explain(payload, error, hint)
    if services is not None:
        payload["services"] = services
        payload["error"] += " Running services: " + (", ".join(services) or "none") + "."
    if hint:
        payload["hint"] = _named(args, hint, receipt)
    if reason is not None:
        # A newer server named the cause; older servers send none and keep
        # the generic hint above. The outer code never changes.
        payload["reason"] = reason
        if locator is not None:
            payload["locator"] = locator
        payload["hint"] = _named(args, _reason_hint(args, reason, locator), receipt)
    if getattr(args, "json", False):
        print(json.dumps(payload, sort_keys=True), file=stream or sys.stdout)
    else:
        print(f"{code}: {payload['error']} " + " ".join(
            f"{key}={value}" for key, value in _handle(receipt, request_id).items()), file=sys.stderr)
        if reason is not None:
            print(f"reason: {reason}" + (f" ({locator})" if locator else ""), file=sys.stderr)
        if "hint" in payload:
            print(f"hint: {payload['hint']}", file=sys.stderr)
    raise SystemExit(exit_code)


@contextmanager
def _original_stdin(without_input=False):
    descriptor = host_exec.stdin_source(without_input=without_input)
    if descriptor != subprocess.DEVNULL:
        yield descriptor
        return
    # -n and TTY/unavailable stdin retain host exec's empty-input behavior. The SDK
    # requires an actual descriptor because it hashes the complete input once.
    with open(os.devnull, "rb") as empty:
        yield empty.fileno()


def _render(args, result, receipt, request_id):
    # The SDK validated the inner target, service, underlying exit and capture.
    # Keep the existing JSON projection and add only the original job handle.
    payload = {key: result[key] for key in (
        "ok", "code", "exit_code", "remote", "target", "service", "duration_ms",
        "stdout", "stderr", "stdout_truncated", "stderr_truncated", "error", "audit",
        "hint", "step", "cause", "error_type") if key in result}
    byte_capture = "stdout_bytes" in result or "stderr_bytes" in result
    if byte_capture or result.get("output_encoding") == "artifact-bytes":
        if (result.get("output_encoding") != "artifact-bytes" or
                any(type(result.get(key)) is not bytes for key in ("stdout_bytes", "stderr_bytes"))):
            raise ValueError("original capture bytes are incomplete")
        byte_capture = True
        # JSON's public default stays the original UTF-8 replacement projection.
        # Exact bytes are a local SDK result, never another JSON/log encoding.
        payload["stdout"] = result["stdout_bytes"].decode("utf-8", errors="replace")
        payload["stderr"] = result["stderr_bytes"].decode("utf-8", errors="replace")
    elif result.get("ok") or "stdout" in result or "stderr" in result:
        # This caller requested artifact mode. A known terminal pre-effect
        # refusal may have no capture, but UTF-8 log output is not a substitute.
        raise ValueError("original artifact capture is unavailable")
    if getattr(args, "json", False):
        print(json.dumps({**payload, **_handle(receipt, request_id)}, sort_keys=True))
    else:
        if byte_capture:
            _write_bytes(sys.stdout, result["stdout_bytes"])
            _write_bytes(sys.stderr, result["stderr_bytes"])
        else:
            sys.stdout.write(payload.get("stdout", ""))
            sys.stderr.write(payload.get("stderr", ""))
        if not payload.get("ok") and "error" in payload:
            # A refusal inside the job: say which one, and which job to read.
            print(f"sb host exec: {payload['code']}: {payload['error']} " + " ".join(
                f"{key}={value}" for key, value in _handle(receipt, request_id).items()), file=sys.stderr)
            if "hint" in payload:
                print(f"hint: {payload['hint']}", file=sys.stderr)
        cut = [name for name in ("stdout", "stderr") if payload.get(f"{name}_truncated") is True]
        if cut:
            # Feedback 49285d31: a cut stream must never pass for the whole output.
            print(f"sb host exec: {host_exec.OUTPUT_TRUNCATED}: {' and '.join(cut)} stopped at "
                  f"{host_exec.CAPTURE_LIMIT >> 20} MiB; read large output in parts "
                  "(dd bs=700000 skip=N count=1) or copy it out with a file", file=sys.stderr)
            if not result["exit_code"]:
                sys.stdout.flush()
                raise SystemExit(host_exec.EXIT_OUTPUT_TRUNCATED)
    # A closed reader shows here, not at interpreter exit where no cause is told.
    sys.stdout.flush()
    if result["exit_code"]:
        raise SystemExit(result["exit_code"])


def _write_bytes(stream, content):
    if not content:
        return
    stream.flush()
    sink = stream.buffer
    view = memoryview(content)
    while view:
        count = sink.write(view)
        if type(count) is not int or not 0 < count <= len(view):
            raise OSError("capture output was not completely written")
        view = view[count:]
    sink.flush()


def _drop_stdout():
    """Stop later writes, and the flush at exit, from failing on the same broken stdout."""
    try:
        with open(os.devnull, "wb") as sink:
            os.dup2(sink.fileno(), sys.stdout.fileno())
    except (OSError, ValueError):
        pass  # Not a real descriptor.


def _output_lost(args, result, receipt, request_id, error):
    """The command finished, but the reader of this process's output went away."""
    _drop_stdout()
    status = result["exit_code"]
    _fail(args, "host_exec_output_write_failed", request_id, acceptance="accepted", receipt=receipt,
          exit_code=status or 1, stream=sys.stderr,
          detail=f"The command finished with exit {status}, but its output could not be written here "
                 f"({type(error).__name__}): the program reading it may have stopped.")


def _interrupted(args, request_id):
    _fail(args, "host_exec_interrupted", request_id, acceptance="not_accepted", exit_code=130)


def _prepare(args, record):
    """``(capability read, target snapshot)``; read-only, so one transient failure is tried again."""
    from sandbox.application.server_cli_exec import read_exec_capabilities_beside
    from sandbox.application.server_cli_exec_cause import is_transient
    from sandbox.application.server_cli_targets import ServerTargetRefused, observe_server_cli_target
    started, budget = time.monotonic(), {}
    while True:
        installed = read_exec_capabilities_beside(args.remote, record)
        try:
            return installed, observe_server_cli_target(args.remote, target=getattr(args, "target", None),
                name=getattr(args, "name", None), environment=getattr(args, "environment", None),
                registration=record, **budget)
        except Exception as error:
            left = PREPARE_SECONDS - PREPARE_RETRY_WAIT - (time.monotonic() - started)
            if budget or left < 5 or isinstance(error, ServerTargetRefused) or not is_transient(error):
                raise
            budget = {"budget_seconds": min(45, left)}
            time.sleep(PREPARE_RETRY_WAIT)


def dispatch_exec_if_selected(args) -> bool:
    """Run before controller config and preserve the original synchronous CLI."""
    from sandbox.application.server_cli import server_cli_context_if_selected, ServerCLIUnavailable
    request_id = getattr(args, "request_id", None) or "host-exec-" + secrets.token_hex(12)
    args._server_cli_request_id = request_id
    if not isinstance(request_id, str) or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", request_id) is None:
        _fail(args, "host_exec_usage", None, acceptance="not_accepted", exit_code=2,
              detail="--request-id must be 1 to 64 letters, digits, dots, dashes or underscores; nothing was submitted.")
    try:
        context = server_cli_context_if_selected()
        if context is not None:
            if args.remote != context.origin_remote_name:
                return False
            # This receiver is already the genuine retained child. Dispatch
            # directly before configuration/migration can enter any writers.
            from sandbox.commands.host_exec import cmd_host_exec
            try:
                cmd_host_exec(args)
            except Exception as error:
                _fail(args, "server_cli_exec_observation_unavailable", context.request_id,
                      acceptance="accepted", receipt={"job_id": context.job_id}, error=error)
            return True
        from sandbox.core import _remote
        record = _remote.get_remote(args.remote)
        if not isinstance(record, dict) or not record.get("joined") or record.get("control_transport") != "tailscale":
            return False
        if getattr(args, "credential_scope", None) is not None or any(
                getattr(args, key, None) is not None for key in (
                    "credential_project", "credential_source", "credential_source_revision",
                    "credential_profile", "credential_profile_revision")):
            from sandbox.application.server_cli_exec_cause import tagged
            _fail(args, "server_cli_exec_unavailable", request_id, acceptance="not_accepted",
                  error=tagged(ServerCLIUnavailable(), "credentials_unsupported"))
        timeout = host_exec.parse_timeout(getattr(args, "timeout", None))
        command = getattr(args, "exec_argv", None)
        service = getattr(args, "service", None)
        target, name = getattr(args, "target", None), getattr(args, "name", None)
        problem = _usage_problem(args)
        if problem is not None:
            _fail(args, "host_exec_usage", request_id, acceptance="not_accepted", exit_code=2,
                  detail=f"This host exec request cannot be sent: {problem}. Nothing was submitted.")
        # The documented argv bound is checked before any metadata read.
        from sandbox.application.server_cli_exec import _exec_argv
        _exec_argv(command)
        installed, snapshot = _prepare(args, record)
    except host_exec.ExecRefusal as refused:
        _fail(args, "host_exec_usage", request_id, acceptance="not_accepted", exit_code=2,
              detail=f"{refused.detail}. Nothing was submitted.")
    except Exception as error:
        from sandbox.application.server_cli_targets import ServerTargetRefused, TARGET_REFUSAL_CODES
        from sandbox.application.server_cli_exec import ServerCLIExecRefused
        from sandbox.application.server_cli_exec import refusal_reason
        reason, locator = refusal_reason(error)
        if type(error) is ServerTargetRefused and error.code in TARGET_REFUSAL_CODES:
            _fail(args, error.code, request_id, acceptance="not_accepted", reason=reason, locator=locator)
        if type(error) is ServerCLIExecRefused:
            _fail(args, error.code, request_id, acceptance="not_accepted",
                  exit_code=2 if error.code in _REQUEST_REFUSALS else 1, reason=reason, locator=locator)
        _fail(args, "server_cli_exec_unavailable", request_id, acceptance="not_accepted", error=error)
    except KeyboardInterrupt:
        _interrupted(args, request_id)

    from sandbox.application.server_cli_exec import (
        submit_server_cli_exec, read_server_cli_exec_result, recover_server_cli_exec_acceptance,
        refusal_code, refusal_reason, ServerCLIExecAcceptanceUnknown, ServerCLIExecObservationUnavailable)
    from sandbox.application.server_cli_targets import observe_server_cli_target
    from sandbox.jobs.anonymous_input import AnonymousInputNotStarted, AnonymousInputUnavailable
    receipt = None

    def reobserve(budget_seconds=45):
        # Only after the server's explicit "target changed" refusal (no job).
        return observe_server_cli_target(args.remote, target=target, name=name,
                                         environment=getattr(args, "environment", None),
                                         budget_seconds=budget_seconds, registration=record)
    try:
        with _original_stdin(bool(getattr(args, "exec_without_input", False))) as descriptor:
            receipt = submit_server_cli_exec(args.remote, snapshot=snapshot, service=service,
                argv=command, stdin_fd=descriptor, request_id=request_id, timeout_seconds=timeout,
                output_mode="artifact", reobserve=reobserve, installed=installed,
                registration=record, stdin_wait_seconds=getattr(args, "exec_stdin_wait", None))
    except (ServerCLIUnavailable, AnonymousInputUnavailable) as refused:
        code = refusal_code(refused)
        reason, locator = refusal_reason(refused)
        _fail(args, code, request_id, acceptance="not_accepted",
              exit_code=2 if code in _REQUEST_REFUSALS else 1, reason=reason, locator=locator,
              silent_stdin=isinstance(refused, AnonymousInputNotStarted),
              error=refused if code == "server_cli_exec_unavailable" or getattr(refused, "exec_cause", None) else None,
              services=getattr(refused, "running_services", None))
    except ServerCLIExecAcceptanceUnknown as unknown:
        # The receipt was lost, which is not a refusal. Ask the server's ledger
        # once, read-only, for this exact request before reporting unknown.
        try:
            receipt = recover_server_cli_exec_acceptance(args.remote, unknown)
        except KeyboardInterrupt:
            _fail(args, "server_cli_exec_acceptance_unknown", request_id,
                  acceptance="unknown", exit_code=130)
        if receipt is None:
            _fail(args, "server_cli_exec_acceptance_unknown", request_id, acceptance="unknown", error=unknown)
    except KeyboardInterrupt as interrupt:
        if getattr(interrupt, "nothing_sent", False):
            _interrupted(args, request_id)
        _fail(args, "server_cli_exec_acceptance_unknown", request_id,
              acceptance="unknown", exit_code=130)
    except Exception as error:
        # An unexpected exception after entering the submission port cannot
        # prove that its one remote attempt was never accepted, unless the port
        # itself says that nothing was sent.
        if receipt is not None:
            _fail(args, "server_cli_exec_observation_unavailable", request_id,
                  acceptance="accepted", receipt=receipt, error=error)
        if getattr(error, "nothing_sent", False):
            _fail(args, "server_cli_exec_unavailable", request_id, acceptance="not_accepted", error=error)
        _fail(args, "server_cli_exec_acceptance_unknown", request_id, acceptance="unknown", error=error)

    unusable = 0
    try:
        original_deadline = datetime.fromisoformat(receipt["execution_policy"]["provenance"][
            "server_cli.absolute_deadline_at"].replace("Z", "+00:00"))
        remaining = (original_deadline - datetime.now(timezone.utc)).total_seconds()
        stop = time.monotonic() + max(0, remaining)
        while True:
            # At least one original-job observation is safe after the effect
            # deadline. It may establish the terminal result without rerunning.
            # Result observation has several authenticated metadata/artifact
            # requests. Keep its finite read budget separate from the original
            # effect deadline; a late terminal read must not rerun execution.
            # One failed read (an SSH reconnect, a busy registry) says nothing
            # about the job, so keep polling; report it only once the original
            # deadline passes with no valid observation.
            try:
                observed = read_server_cli_exec_result(args.remote, receipt, budget_seconds=60,
                    wait_seconds=RESULT_WAIT_SECONDS, registration=record)
            except ServerCLIExecObservationUnavailable as failed:
                # A finished job whose own output is unusable stays that way; any
                # other failure may clear.
                unusable = unusable + 1 if failed.lifecycle and failed.exec_cause in {
                    "result_incomplete", "capture_unusable"} else 0
                if stop - time.monotonic() <= 0 or unusable >= UNUSABLE_READS:
                    raise
                observed, interval = {"result": None}, 5  # back off; some failures never clear
            else:
                interval = 1
            if observed["result"] is not None:
                try:
                    _render(args, observed["result"], receipt, request_id)
                except OSError as error:
                    _output_lost(args, observed["result"], receipt, request_id, error)
                return True
            remaining = stop - time.monotonic()
            if remaining <= 0:
                raise ServerCLIExecObservationUnavailable(receipt, cause="still_running")
            time.sleep(min(interval, remaining))
    except (Exception, KeyboardInterrupt) as error:
        _fail(args, "server_cli_exec_observation_unavailable", request_id,
              acceptance="accepted", receipt=receipt,
              error=None if isinstance(error, KeyboardInterrupt) else error,
              exit_code=130 if isinstance(error, KeyboardInterrupt) else 1)
