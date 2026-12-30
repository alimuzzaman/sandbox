"""Why one joined ``sb host exec`` failed: a closed step, cause and next command.

Controller-side reporting only. Every text here is fixed: a provider message, a
path or an exception's own text is never forwarded, only its class name. Nothing
here is sent to a server, and nothing here submits or repeats a command.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import subprocess


@dataclass(frozen=True)
class Cause:
    text: str
    # ``{remote}`` is the registered alias the caller passed.
    hint: str
    # The same read may answer differently a moment later.
    transient: bool = False


_STATUS = "check sb remote service status {remote}"
_RETRY = _STATUS + ", then retry"

CAUSES = {
    "remote_unreachable": Cause("the remote did not answer", _RETRY, True),
    "remote_ssh_timeout": Cause("an SSH call to the remote timed out", _RETRY, True),
    "remote_home_resolution_timeout": Cause("the remote's Sandbox home could not be read in time", _RETRY, True),
    "remote_budget_exhausted": Cause("the remote answered too slowly for this read's time limit", _RETRY, True),
    "remote_job_transport_error": Cause(
        "the server's read command failed or its answer could not be read", _RETRY, True),
    "response_invalid": Cause("the server's answer did not have the expected form", _RETRY, True),
    "evidence_unavailable": Cause("the server's answer was missing or did not match this request", _RETRY, True),
    "server_cli_capability_unavailable": Cause(
        "the server could not read its own installed service or target records, as during a migrate",
        _RETRY, True),
    "runtime_changed": Cause(
        "the server's installed runtime is not the one its registration names, as during a migrate",
        _RETRY, True),
    "remote_runtime_revision_mismatch": Cause(
        "the server's installed runtime cannot serve this controller",
        "run sb remote service status {remote}: compatibility.state protocol_newer means the server is "
        "older, protocol_too_old means this checkout is; for an older server, "
        "sb remote service migrate {remote} --plan shows what an update replaces"),
    "remote_swap_protocol_mismatch": Cause(
        "the server's control service does not speak the needed protocol",
        _STATUS + "; if it reports a mismatch, sb remote service migrate {remote} --confirm"),
    "contract_missing": Cause(
        "the server's installed runtime does not list the exec or output capture contract",
        _STATUS + "; if it is older, sb remote service migrate {remote} --confirm"),
    "remote_service_ownership_unknown": Cause(
        "the service that answered is not the registered one", _STATUS),
    "remote_target_identity_mismatch": Cause(
        "the machine that answered is not the registered one", _STATUS),
    "registration_changed": Cause(
        "this controller's record of the remote changed while the command was prepared",
        _STATUS + ", then run the command again"),
    "tailnet_ssh_denied": Cause(
        "the tailnet's SSH policy refused the login", "ask the tailnet owner for SSH access, then retry"),
    "tailnet_ssh_check_required": Cause(
        "Tailscale SSH asked for a new sign-in", "open an interactive ssh session to the remote once, then retry"),
    "credentials_unsupported": Cause(
        "a joined remote uses its own credentials; --credential-* options do not apply to host exec",
        "leave the --credential-* options out"),
    "local_error": Cause("a file or process operation on this machine failed", "retry; if it repeats, run sb doctor"),
    "unexpected": Cause("an unexpected error", "retry; if it repeats, file sb feedback with the step and error type"),
    # After the one submission: none of these prove that nothing was accepted.
    "submit_timeout": Cause("the server did not answer before --timeout ran out", ""),
    "connection_lost": Cause("the SSH connection ended without an answer", ""),
    "receiver_failed": Cause("the server's receiver ended without a receipt", ""),
    "reply_unreadable": Cause("the server's answer could not be read as a receipt", ""),
    "reply_mismatch": Cause("the server's receipt does not match the request that was sent", ""),
    # While reading an accepted job's result.
    "still_running": Cause("the job had not ended when --timeout ran out", ""),
    "record_mismatch": Cause("the server's record of the job does not match the request", ""),
    "result_incomplete": Cause("the job's printed result is missing or incomplete", ""),
    "capture_unusable": Cause("the job ended, but its kept output is missing, changed or expired", ""),
}


def tagged(error, cause):
    """``error`` with the closed cause its message stands for."""
    error.exec_cause = cause
    return error


def with_running_services(error, snapshot):
    """``error`` with the services the caller could have named instead."""
    error.running_services = sorted(item["name"] for item in snapshot["services"] if item["index"] == 1)
    return error


@contextmanager
def at_step(step):
    """Name the step an exception left from; the exception itself is unchanged."""
    try:
        yield
    except BaseException as error:
        if not hasattr(error, "exec_step"):
            error.exec_step = step
        raise


def failure_cause(error) -> str:
    """The key in ``CAUSES`` for ``error``; ``unexpected`` when it is none of them."""
    from sandbox.application.server_cli import ServerCLIUnavailable
    from sandbox.resources.host_memory.remote import RemoteProtocolError
    from sandbox.transports.remote_jobs import RemoteJobTransportError
    named = getattr(error, "exec_cause", None)
    if named in CAUSES:
        return named
    if isinstance(error, RemoteJobTransportError):
        if error.remote_code == "server_cli_capability_unavailable":
            return error.remote_code
        if error.connection_failed:
            return "remote_unreachable"
        return error.code if error.code in CAUSES else "remote_job_transport_error"
    if isinstance(error, RemoteProtocolError):
        return error.code if error.code in CAUSES else "response_invalid"
    if isinstance(error, ServerCLIUnavailable):
        return "evidence_unavailable"
    if isinstance(error, (subprocess.TimeoutExpired, TimeoutError)):
        return "remote_ssh_timeout"
    if isinstance(error, OSError):
        return "local_error"
    if isinstance(error, (ValueError, TypeError, KeyError)):
        return "response_invalid"
    return "unexpected"


def is_transient(error) -> bool:
    """Whether a read-only step that failed this way is worth one more try."""
    return CAUSES[failure_cause(error)].transient


# (code, exit status, text). Such a job always exited 1, before it had these
# codes too; 124 is only for a command whose own result says it timed out.
_STOPPED = {
    "timed_out": ("host_exec_job_timed_out", 1, "the server stopped the job at its deadline"),
    "cancelled": ("host_exec_job_cancelled", 1, "the job was cancelled"),
    "interrupted": ("host_exec_job_interrupted", 1, "the job's server process ended early"),
    "failed": ("host_exec_result_missing", 1, "the job failed without printing a result"),
}


def with_stopped_result(result, state):
    """``result`` completed for a job that ended with no output to read.

    The server keeps no output for such a job, so asking again never helps.
    """
    code, exit_code, text = _STOPPED[state["lifecycle"]]
    ran = ("before the command started, so nothing ran" if "started_at" in state and state["started_at"] is None
           else "and kept no output; the command may have run in part, so check its effects before running it again")
    remote = result["receipt"]["execution_policy"]["provenance"]["server_cli.remote_name"]
    return {**result, "result": {"ok": False, "code": code, "exit_code": exit_code, "error": f"{text} {ran}",
        "hint": f"read its state with sb job-status {result['job_id']} --remote {remote}"}}
