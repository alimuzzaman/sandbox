"""Feature-owned CLI adapters for durable job execution and observation."""

from __future__ import annotations

import argparse
import hashlib
import base64
import json
import os
import shutil
import re
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path

from sandbox.application.context import durable_job_dependencies
from sandbox.application.target_service import TargetResolutionError, exact_project_target
from sandbox.jobs import artifacts as artifact_store, digest
from sandbox.jobs.models import (ArtifactQuery, JobSubmission, OutputQuery, SourceIdentity,
                                 TargetRequest, normalize_output_page_bytes,
                                 normalize_output_wait_seconds)
from sandbox.cli_errors import Refusal
from sandbox.jobs.artifacts import ArtifactNotFound
from sandbox.jobs.registry import JobNotFound
from sandbox.registry import CommandSpec, register_specs
from sandbox.services.redaction import require_safe_argv


def _die(message: str) -> None:
    from sandbox.core import die
    die(message)


def _remote_home_cached(command):
    """Run one job command with one $SANDBOX_HOME lookup per remote.

    Submission, workspace staging and every control call resolve the same
    remote home; the cache ends when the command returns.
    """
    import functools

    @functools.wraps(command)
    def run(_cfg, args):
        from sandbox.core._remote import remote_home_cache
        with remote_home_cache():
            return command(_cfg, args)
    return run


def _emit_json_line(payload: dict) -> None:
    """Publish one complete control-plane envelope before process teardown."""
    encoded = json.dumps(payload, sort_keys=True)
    print(encoded, flush=True)


def _server_cli_ancestor_refusal(args, reason='parent_cancelled_or_unavailable'):
    message = ('the original server CLI ancestor no longer permits new admission; '
               'this attempt will not launch a new child. Retain the request and inspect the ledger for any earlier receipt')
    if getattr(args, 'json', False):
        _emit_json_line({'ok': False, 'status': 'refused', 'code': 'server_cli_ancestor_refused',
            'reason': reason, 'request_id': getattr(args, 'request_id', None),
            'acceptance': 'not_started_by_this_attempt', 'receipt_lookup_required': True, 'error': message})
        raise SystemExit(1)
    _die('server_cli_ancestor_refused: ' + message)


def _remote_job_transport_failure(exc, args, operation: str) -> None:
    """Render one bounded remote-job error instead of a traceback.

    Remote control responses are untrusted.  Keep the transport's redacted
    envelope at the CLI edge, especially when a controller returned malformed
    JSON or a truncated page alongside retained job data.
    """
    payload = exc.to_payload(
        remote=getattr(args, "remote", None), operation=operation,
    )
    if bool(getattr(args, "json", False)):
        _emit_json_line(payload)
        raise SystemExit(1)
    from sandbox.readiness.errors import human_refusal
    readiness_message = human_refusal(payload)
    if readiness_message is not None:
        _die(readiness_message)
    from sandbox.application.job_wait import lookup_hint, no_receipt_text
    _die(f"{payload['error']} ({payload['code']}). {no_receipt_text(payload)}{lookup_hint(payload)}")


def _typed_refusals(default_code: str):
    """Render a command's refusals as one typed line instead of a traceback."""
    import functools

    def wrap(command):
        @functools.wraps(command)
        def run(_cfg, args):
            from sandbox.application.job_wait import refusal_from_error, refusal_text
            from sandbox.transports.remote_jobs import RemoteJobTransportError
            try:
                return command(_cfg, args)
            except RemoteJobTransportError as exc:
                _remote_job_transport_failure(exc, args, "job-reconcile")
            except ValueError as exc:
                refusal = refusal_from_error(exc, default_code)
            if getattr(args, "json", False):
                _emit_json_line(refusal)
                raise SystemExit(1)
            _die(refusal_text(refusal))
        return run
    return wrap


def _refuse_non_git_source(args, *, operation: str = "job-start", project_dir=None) -> None:
    """Refuse a remote job whose ``--project-dir`` is not a git checkout.

    Runs before target resolution and any remote call, and names the
    directory exactly as supplied: project resolution can widen a non-git
    directory to an unrelated ancestor such as the home directory.
    """
    from sandbox.core._remote import SourceNotGitCheckout, require_git_checkout
    supplied = os.path.abspath(os.path.expanduser(
        str(project_dir or getattr(args, "project_dir", None) or ".")))
    try:
        require_git_checkout(supplied)
        return
    except SourceNotGitCheckout as exc:
        refusal = exc
    remote_name = getattr(args, "remote", None)
    if operation == "job-start":  # A workflow needs the checkout; a command may not.
        refusal.offer_current_files(remote_name)
    if getattr(args, "json", False):
        _emit_json_line(refusal.payload(remote=remote_name, operation=operation))
        raise SystemExit(1)
    _die(f"{refusal.error_code}: {refusal}{refusal.alternative}")


# What ``--no-source`` leaves no meaning for: (attribute, option, its unset value).
_SOURCE_OPTIONS = (
    ("local", "--local", False), ("workspace", "--workspace", None),
    ("cwd_relative", "--cwd-relative", "."), ("exact_project_dir", "--exact-project-dir", False),
    ("source_commit", "--source-commit", None), ("source_identity", "--source-identity", None),
    ("source_dirty_digest", "--source-dirty-digest", None),
    ("source_content_digest", "--source-content-digest", None),
    ("materialization_source_root", "--materialization-source-root", None),
    ("execution_policy_json", "--execution-policy-json", None),
    ("server_cli", "--server-cli", False),
)


def _require_no_source_options(args) -> None:
    from sandbox.transports.remote_jobs import RemoteJobRefused
    given = [option for name, option, unset in _SOURCE_OPTIONS
             if getattr(args, name, unset) not in (unset, None)]
    if given:
        raise RemoteJobRefused(
            "no_source_conflict", "--no-source uploads nothing and gives every job its own workspace "
            f"name; leave out {', '.join(given)}")


def _remote_timeout_failure(exc, args, operation: str) -> None:
    """Render a raw remote timeout as the typed transport envelope, or re-raise."""
    from sandbox.transports.remote_jobs import remote_timeout_error
    mapped = remote_timeout_error(exc)
    if mapped is None:
        raise exc
    _remote_job_transport_failure(mapped, args, operation)


def _local_job_not_found(job_id: str) -> dict:
    """Return a stable, path-free recovery receipt for local observation."""
    return {
        "ok": False,
        "code": "job_not_found",
        "job_id": job_id,
        "error": "job was not found in the local durable-job ledger",
        "hint": (
            "The job may belong to a configured remote; run `./sb remote list` "
            "and retry `./sb job-status <job-id> --remote <name> --json`."
        ),
    }


def _source_identity(root: str) -> SourceIdentity:
    # Local execution still has an identity. Remote submission replaces this with
    # the deploy identity returned by the deployment transport before acceptance.
    canonical_root = str(Path(root).expanduser().resolve())
    return SourceIdentity("sha256:" + hashlib.sha256(canonical_root.encode()).hexdigest())


def _resolved_project_identity(target) -> str:
    """Return only the resolver-owned canonical project identity.

    A source-root digest is intentionally not a project identity fallback: the
    same project can be submitted from a staged checkout whose path differs
    from the caller's canonical root.  Detached nested controllers may pass an
    explicit identity separately, but every producer that has a resolved target
    must use this value for ``JobSubmission.project_identity``.
    """
    try:
        value = target.project_identity
    except (AttributeError, ValueError):
        sources = getattr(target, "sources", None)
        value = sources.get("identity") if isinstance(sources, dict) else None
    if not isinstance(value, str) or not value.strip():
        raise ValueError("resolved target has no canonical project identity")
    return value


def _resolved_execution_policy(target, args):
    """Resolve once at the caller boundary, or validate a remote wire value."""
    from sandbox.config.runtime import execution_policy_from_wire, resolve_execution_policy

    encoded = getattr(args, "execution_policy_json", None)
    if encoded is not None:
        try:
            raw = base64.b64decode(encoded.encode(), validate=True).decode()
            return execution_policy_from_wire(json.loads(raw))
        except (TypeError, ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            _die(f"invalid resolved execution policy: {exc}")
    try:
        return resolve_execution_policy(
            getattr(target, "runtime_policy", None), workspace=getattr(target, "workspace_label", None),
            execution_profile=getattr(args, "profile", None), timeout_seconds=getattr(args, "timeout", None),
            stall_seconds=getattr(args, "stall_seconds", None),
            cancel_grace_seconds=getattr(args, "cancel_grace_seconds", None),
            cancel_on_stall=getattr(args, "cancel_on_stall", None),
            cleanup_policy=getattr(args, "cleanup_policy", None),
            fallback_profile=getattr(args, "fallback_profile", "exec"),
        )
    except ValueError as exc:
        _die(str(exc))


def _resolved_output_profile(target, explicit: str | None) -> str:
    from sandbox.config.runtime import normalize_runtime_policy

    runtime = normalize_runtime_policy(getattr(target, "runtime_policy", None))
    workspace = runtime["workspaces"].get(getattr(target, "workspace_label", runtime["workspace"]), {})
    name = (explicit if explicit is not None else workspace.get("outputProfile")
            if workspace.get("outputProfile") is not None else runtime["outputProfile"])
    if name not in runtime["outputProfiles"]:
        _die(f"unknown output profile {name!r}")
    return name


def configure_start_parser(parser) -> None:
    parser.description = ("Start a detached durable job from explicit argv after --. A --remote "
                          "job uploads --project-dir, so it must be a git checkout with at least "
                          "one commit; use --local for a plain directory, or --no-source for a "
                          "remote command that needs no project files.")
    parser.add_argument("--project-dir", default=".",
                        help="project checkout (default: .); a --remote job needs a git checkout "
                             "with at least one commit (--project-dir <git-repo>)")
    parser.add_argument("--exact-project-dir", action="store_true",
                        help="record --project-dir itself as the job's project root instead of "
                             "the project root above it; it must lie inside that project (local jobs "
                             "only: leave it out with --remote)")
    parser.add_argument("--no-source", action="store_true",
                        help="upload nothing: run the command on the remote in a folder kept for "
                             "this project's --no-source jobs. For a command that needs only the "
                             "server, such as a status check; --project-dir may be any directory")
    parser.add_argument("--project-identity",
                        help="canonical project identity supplied by a detached controller")
    parser.add_argument("--kind", default="exec", help=argparse.SUPPRESS)
    parser.add_argument('--server-cli', action='store_true',
                        help='run the fixed installed host CLI as a retained local job')
    parser.add_argument('--server-cli-target', help=argparse.SUPPRESS)
    parser.add_argument('--server-cli-revision', help=argparse.SUPPRESS)
    parser.add_argument('--server-cli-marker', help=argparse.SUPPRESS)
    parser.add_argument('--server-cli-origin', help=argparse.SUPPRESS)
    parser.add_argument('--server-cli-target-metadata', help=argparse.SUPPRESS)
    parser.add_argument('--server-cli-exec-selector', help=argparse.SUPPRESS)
    parser.add_argument('--parent-job-id', help=argparse.SUPPRESS)
    parser.add_argument("--materialization-source-root", help=argparse.SUPPRESS)
    target = parser.add_mutually_exclusive_group()
    target.add_argument("--local", action="store_true")
    target.add_argument("--remote")
    parser.add_argument("--workspace")
    parser.add_argument("--cwd-relative", default=".",
                        help="working directory relative to the resolved project checkout")
    parser.add_argument("--timeout", type=int)
    parser.add_argument("--stall-seconds", type=int)
    parser.add_argument("--cancel-grace-seconds", type=int)
    parser.add_argument("--cancel-on-stall", action="store_true", default=None)
    parser.add_argument("--no-cancel-on-stall", action="store_false", dest="cancel_on_stall")
    parser.add_argument("--cleanup-policy", choices=("retain", "always", "on-success", "ephemeral"))
    parser.add_argument(
        "--profile", "--execution-profile", default=None,
        help=("execution deadline profile (built-ins: exec, unit, integration, e2e, ci, "
               "overall, overnight; default: exec)"),
    )
    parser.add_argument("--output-profile")
    parser.add_argument("--execution-policy-json", help=argparse.SUPPRESS)
    parser.add_argument("--request-id")
    parser.add_argument("--source-identity")
    parser.add_argument('--source-content-digest', help=argparse.SUPPRESS)
    parser.add_argument("--source-commit")
    parser.add_argument("--source-dirty-digest")
    parser.add_argument("--wait", action="store_true",
                        help="wait for the outcome inside a bounded budget (see --wait-timeout)")
    parser.add_argument("--wait-timeout", type=int, default=None, metavar="SECONDS",
                        help="--wait budget in whole seconds (default 300, clamped to 1-7200); "
                             "a job still running returns status=pending with a resume_cmd and "
                             "exits 75 (EX_TEMPFAIL): resume it, never resubmit. Exit 0 = "
                             "succeeded, 1 = failed or refused")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("command", nargs="...", help="argv after --")


def configure_status_parser(parser) -> None:
    parser.add_argument("job_id", nargs="?")
    parser.add_argument("--job-id", dest="job_id_option",
                        help="accepted job identifier (alias for the positional argument)")
    _add_job_target_selectors(parser)
    parser.add_argument("--wait", action="store_true",
                        help="poll until the job ends or --max-seconds passes; returns a resumable summary")
    parser.add_argument("--max-seconds", "--wait-timeout", dest="max_seconds", type=int,
                        default=None, metavar="SECONDS",
                        help="--wait budget in whole seconds (default 300, clamped to 1-7200); "
                             "exits 75 (EX_TEMPFAIL) while pending or unobservable, "
                             "1 on a failed job, 0 on success")
    parser.add_argument("--follow-children", action="store_true",
                        help="also wait for the retained child_jobs of a server-cli parent; "
                             "ok only when every child succeeded (implies --wait)")
    parser.add_argument("--json", action="store_true")


def _add_job_target_selectors(parser) -> None:
    """Accept the same --local/--remote selectors job-start takes.

    Local is the default for inspection, so --local is accepted as an explicit
    no-op; this lets callers reuse the submission's selector unchanged.
    """
    target = parser.add_mutually_exclusive_group()
    target.add_argument("--local", action="store_true",
                        help="inspect a local durable job (the default)")
    target.add_argument("--remote")


def configure_output_parser(parser) -> None:
    parser.add_argument("job_id", nargs="?")
    parser.add_argument("--job-id", dest="job_id_option",
                        help="accepted job identifier (alias for the positional argument)")
    parser.add_argument("--stream", choices=("combined", "stdout", "stderr"), default="combined")
    position = parser.add_mutually_exclusive_group()
    position.add_argument("--cursor")
    position.add_argument("--offset", type=int)
    position.add_argument("--tail-bytes", type=int)
    position.add_argument("--lines", type=int)
    position.add_argument("--since", help="RFC 3339 timestamp or Unix seconds")
    parser.add_argument(
        "--max-bytes", type=int, default=65536,
        help="bounded output page, 1-262144 bytes (default 65536)",
    )
    parser.add_argument("--encoding", choices=("utf8", "base64"), default="utf8")
    parser.add_argument("--profile", default="full", help="declarative retained-output presentation profile")
    parser.add_argument("--follow", action="store_true")
    parser.add_argument("--wait-seconds", type=_parse_output_wait_argument, default=0,
                        help="bounded retained-log long poll, 0-20 whole seconds (default 0; 0 disables waiting)")
    _add_job_target_selectors(parser)
    parser.add_argument("--json", action="store_true")


def _parse_output_wait_argument(value: str) -> object:
    """Keep malformed CLI input available for the command's JSON error path.

    ``argparse(type=int)`` exits before ``cmd_job_output`` can emit the stable
    ``invalid_output_query`` envelope. Valid decimal whole seconds are decoded
    here; everything else is passed through to the shared normalizer.
    """
    if isinstance(value, str) and re.fullmatch(r"[+-]?\d+", value):
        try:
            return int(value)
        except ValueError:
            pass
    return value


def _job_list_limit(value: str) -> int:
    """argparse type: a bounded page size, refused as a usage error."""
    try:
        limit = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("must be an integer between 1 and 200") from None
    if not 1 <= limit <= 200:
        raise argparse.ArgumentTypeError("must be between 1 and 200")
    return limit


def configure_list_parser(parser) -> None:
    parser.add_argument("--limit", type=_job_list_limit, default=50)
    project = parser.add_mutually_exclusive_group()
    project.add_argument("--project-dir")
    project.add_argument("--project-identity", help=argparse.SUPPRESS)
    parser.add_argument("--workspace")
    parser.add_argument("--active-only", action="store_true")
    parser.add_argument("--lifecycle", help=argparse.SUPPRESS)
    parser.add_argument("--kind", help=argparse.SUPPRESS)
    parser.add_argument("--cursor-job-id", help="Continue after page.next_cursor from job-list")
    parser.add_argument("--remote")
    parser.add_argument("--json", action="store_true")


def configure_cancel_parser(parser) -> None:
    parser.add_argument("job_id", type=_job_id_argument)
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--remote")
    parser.add_argument("--json", action="store_true")


def configure_retry_parser(parser) -> None:
    parser.add_argument("job_id", type=_job_id_argument)
    parser.add_argument("--request-id")
    parser.add_argument("--remote")
    parser.add_argument("--json", action="store_true")


def configure_cleanup_parser(parser) -> None:
    parser.add_argument("job_id", type=_job_id_argument)
    parser.add_argument("--logs", action="store_true")
    parser.add_argument("--artifacts", action="store_true")
    parser.add_argument("--metrics", action="store_true")
    parser.add_argument("--confirm", "--yes", dest="confirm", action="store_true",
                        help="required before retained job data is removed")
    parser.add_argument("--remote")
    parser.add_argument("--json", action="store_true")


def configure_metrics_parser(parser) -> None:
    parser.add_argument("job_id", type=_job_id_argument)
    parser.add_argument("--limit", type=int, default=500)
    parser.add_argument("--remote")
    parser.add_argument("--json", action="store_true")


def configure_artifacts_parser(parser) -> None:
    parser.add_argument("job_id", type=_job_id_argument)
    parser.add_argument("--remote")
    parser.add_argument("--json", action="store_true")


def configure_artifact_get_parser(parser) -> None:
    parser.add_argument("job_id", type=_job_id_argument)
    parser.add_argument("artifact_id")
    parser.add_argument("--offset", type=int, default=0)
    parser.add_argument("--max-bytes", type=int, default=1_048_576)
    parser.add_argument("--output-file")
    parser.add_argument("--remote")
    parser.add_argument("--json", action="store_true")


def configure_reconcile_parser(parser) -> None:
    parser.add_argument("--limit", type=int, default=200)
    parser.add_argument("--job-id", help="plan recovery of only this original server host-exec lease")
    parser.add_argument("--confirm", action="store_true", help="retire the exact planned original exec lease")
    parser.add_argument("--expected-plan", help="sha256 plan binding required with --confirm")
    parser.add_argument("--remote",
                        help="reconcile durable jobs on a provisioned remote controller")
    parser.add_argument("--json", action="store_true")


def configure_retention_parser(parser) -> None:
    parser.add_argument("--retention-days", type=int, default=7)
    parser.add_argument("--limit", type=int, default=200)
    parser.add_argument("--cursor", dest="cursor_job_id", default=None,
                        help="job ID cursor to paginate retention sweep")
    parser.add_argument("--storage-pressure", action="store_true",
                        help="reclaim oldest terminal data only when below the disk reserve")
    parser.add_argument("--json", action="store_true")


def configure_matrix_parser(parser) -> None:
    parser.description = "Fan out one explicit argv into isolated durable workspace jobs."
    parser.add_argument("--project-dir", default=".")
    parser.add_argument("--exact-project-dir", action="store_true",
                        help="record --project-dir itself as the job's project root instead of "
                             "the project root above it; it must lie inside that project (local jobs "
                             "only: leave it out with --remote)")
    parser.add_argument("--project-identity",
                        help="canonical project identity supplied by a detached controller")
    target = parser.add_mutually_exclusive_group()
    target.add_argument("--local", action="store_true")
    target.add_argument("--remote")
    parser.add_argument("--workspace", action="append",
                        help="isolated workspace label; repeat for each matrix cell")
    parser.add_argument("--timeout", type=int)
    parser.add_argument("--profile", "--execution-profile", default=None)
    parser.add_argument("--stall-seconds", type=int)
    parser.add_argument("--cancel-grace-seconds", type=int)
    parser.add_argument("--cancel-on-stall", action="store_true", default=None)
    parser.add_argument("--no-cancel-on-stall", action="store_false", dest="cancel_on_stall")
    parser.add_argument("--cleanup-policy", choices=("retain", "always", "on-success", "ephemeral"))
    parser.add_argument("--output-profile")
    parser.add_argument("--spec-json", help="internal encoded matrix child submission plan")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("command", nargs="...")


def _require_local_executable(command, project_root: str, cwd_relative: str,
                              *, as_json: bool) -> None:
    """Refuse a local job whose program cannot be found before accepting it.

    A durable job for a missing executable used to be accepted and then fail
    in the supervisor, which reads like a launched job to the caller.
    """
    if not command:
        return
    program = str(command[0])
    if "/" in program:
        candidate = Path(program) if Path(program).is_absolute() \
            else Path(project_root) / cwd_relative / program
        found = candidate.is_file() and os.access(candidate, os.X_OK)
    else:
        found = shutil.which(program) is not None
    if found:
        return
    payload = {"ok": False, "code": "executable_unavailable",
               "error": f"executable {program!r} was not found or is not executable"}
    if as_json:
        _emit_json_line(payload)
        raise SystemExit(1)
    _die(f"{payload['code']}: {payload['error']}")

def _remote_status_reader(transport, remote_name: str):
    """One remote status read; a transport blip becomes a retryable read failure.

    The job is already accepted, so no read failure may end the wait without
    its job_id: anything the remote side raises (the home lookup before the
    call included) counts as one failed read, retried inside the budget.
    """
    from sandbox.application.job_wait import ObservationReadError
    from sandbox.core._remote import RemoteHomeResolutionTimeout
    from sandbox.transports.remote_jobs import RemoteJobTransportError

    def read(job_id: str, *, budget_seconds: float | None = None) -> dict:
        try:
            return transport.status(remote_name, job_id, budget_seconds=budget_seconds)
        except (RemoteJobTransportError, RemoteHomeResolutionTimeout,
                subprocess.TimeoutExpired, OSError, RuntimeError, ValueError) as exc:
            raise ObservationReadError(type(exc).__name__) from None
    return read


def _job_observer(read_state, owner, *, remote: str | None, interval: float):
    """``owner`` is the remote transport or the local job service (tail reads)."""
    from sandbox.application.job_wait import TAIL_BYTES, JobObserver
    if remote:
        def read_tail(job_id, *, budget_seconds):
            return owner.read_output(remote, job_id, tail_bytes=TAIL_BYTES,
                                     budget_seconds=budget_seconds)
    else:
        read_tail = lambda job_id: owner.read_output(job_id, OutputQuery(tail_bytes=TAIL_BYTES))
        read_local = read_state

        def read_state(job_id):
            from sandbox.application.job_wait import ObservationReadError
            try:
                return digest.attach(read_local(job_id), owner)
            except JobNotFound:
                raise ObservationReadError("job not found", settled=True) from None

    return JobObserver(read_state, remote=remote, read_tail=read_tail, interval=interval,
                       bounded_reads=bool(remote))


@_remote_home_cached
def cmd_job_start(_cfg, args) -> None:
    if getattr(args, 'server_cli_exec_selector', None) is not None:
        from sandbox.application.server_cli_exec import receive_server_cli_exec
        from sandbox.application.server_cli import ServerCLIUnavailable
        from sandbox.jobs.anonymous_input import AnonymousInputUnavailable
        try:
            accepted = receive_server_cli_exec(args, stdin_fd=__import__('sys').stdin.fileno())
        except (ServerCLIUnavailable, AnonymousInputUnavailable) as error:
            from sandbox.application.server_cli_exec import refusal_code, refusal_reason
            # One closed code names the cause; the text stays fixed so no
            # stdin, argv or path detail reaches the controller. Protocol 29
            # adds the closed ``reason`` and a project-relative ``locator``.
            refusal = {'ok': False, 'code': refusal_code(error),
                'status': 'refused', 'error': 'fixed server exec could not be admitted; no job was accepted'}
            reason, locator = refusal_reason(error)
            if reason is not None:
                refusal['reason'] = reason
                if locator is not None:
                    refusal['locator'] = locator
            _emit_json_line(refusal)
            raise SystemExit(1)
        _emit_json_line(accepted)
        return
    command = list(getattr(args, "command", ()) or ())
    if command[:1] == ["--"]:
        command = command[1:]
    if not command:
        _die("usage: ./sb job-start [target options] -- <argv...>")
    no_source = bool(getattr(args, "no_source", False))
    if no_source:
        _require_no_source_options(args)
    server_cli = bool(getattr(args, 'server_cli', False))
    if server_cli:
        from sandbox.application.server_cli import capabilities, fixed_argv, validate_target_metadata
        cap = capabilities()
        from sandbox.core._remote import validate_remote_name
        origin_remote_name = validate_remote_name(getattr(args, 'server_cli_origin', None))
        routing = validate_target_metadata(json.loads(getattr(args, 'server_cli_target_metadata', '{}')))
        if (getattr(args, 'remote', None) or not getattr(args, 'local', False)
                or getattr(args, 'server_cli_target', None) != cap['target_identity']
                or getattr(args, 'server_cli_revision', None) != cap['runtime_revision']
                or getattr(args, 'server_cli_marker', None) != cap['ownership_marker']
                or not getattr(args, 'request_id', None)):
            _die('server_cli_capability_unavailable: fixed server CLI binding is missing or changed')
        command = list(fixed_argv(command))
    elif getattr(args, 'kind', None) == 'server-cli':
        _die('server_cli_capability_unavailable: use the fixed server CLI contract')
    if not no_source and getattr(args, "remote", None) and not getattr(args, "local", False):
        _refuse_non_git_source(args)
    # Never invent a request_id on the remote-transport receiver path: an older
    # controller that omitted --request-id validates payload["request_id"] == None
    # via require_retained_acceptance() and rejects an unexpected server-minted id.
    remote_receiver = bool(
        getattr(args, "exact_project_dir", False)
        or getattr(args, "execution_policy_json", None)
        or getattr(args, "materialization_source_root", None)
        or getattr(args, "source_identity", None)
        or getattr(args, "sync_relationship_id", None)
    )
    if (not server_cli and not remote_receiver
            and not getattr(args, "request_id", None)):
        # Bind one request id before any transport call: a lost
        # acknowledgement can then be looked up (and replayed idempotently)
        # instead of risking a second submission.
        from sandbox.application.job_wait import new_request_id
        args.request_id = new_request_id()
    dependencies = durable_job_dependencies()
    try:
        target = dependencies["target_service"].resolve(TargetRequest(
            project_dir=getattr(args, "project_dir", "."),
            local=getattr(args, "local", False), remote=getattr(args, "remote", None),
            workspace=getattr(args, "workspace", None),
            required_capability="job.exec" if getattr(args, "remote", None) else None,
        ))
        if getattr(args, "exact_project_dir", False):
            target = exact_project_target(target, getattr(args, "project_dir", "."))
    except TargetResolutionError as exc:
        from sandbox.readiness.errors import raise_registration_refusal
        raise_registration_refusal(exc)
        _die(f"{exc.code}: {exc}")
    workspace_label = target.workspace_label
    if no_source:
        if target.kind != "remote":
            from sandbox.transports.remote_jobs import RemoteJobRefused
            raise RemoteJobRefused("no_source_conflict", "--no-source is for a remote job; name "
                                   "the server with --remote NAME")
        from sandbox.application.server_cli import no_source_job_label
        workspace_label = no_source_job_label(args.request_id)
    policy = _resolved_execution_policy(target, args)
    parent_job_id = getattr(args, 'parent_job_id', None)
    if parent_job_id and not server_cli:
        _die('parent-job-id requires the fixed server CLI contract')
    if server_cli:
        expected = dict(policy.provenance or {})
        expected.update({'server_cli.target_identity': cap['target_identity'],
                         'server_cli.runtime_revision': cap['runtime_revision'],
                         'server_cli.ownership_marker': cap['ownership_marker'],
                         'server_cli.remote_name': origin_remote_name})
        expected['server_cli.target_metadata'] = json.dumps(routing, sort_keys=True, separators=(',', ':'))
        if parent_job_id:
            from sandbox.application.server_cli import validate_nested_parent
            from sandbox.application.server_cli import ServerCLIUnavailable
            try:
                expected['server_cli.parent_deadline_at'] = validate_nested_parent(parent_job_id,
                    target_identity=cap['target_identity'], marker=cap['ownership_marker'],
                    revision=cap['runtime_revision'], origin_remote_name=origin_remote_name,
                    timeout_seconds=policy.deadline_seconds)
            except ServerCLIUnavailable:
                _server_cli_ancestor_refusal(args)
        from dataclasses import replace
        policy = replace(policy, provenance=expected)
    source = SourceIdentity(
        getattr(args, "source_identity", None)
        or _source_identity(target.project_root).identity,
        getattr(args, "source_commit", None),
        getattr(args, "source_dirty_digest", None),
        getattr(args, "source_content_digest", None),
    )
    project_identity = getattr(args, "project_identity", None) or _resolved_project_identity(target)
    output_profile = _resolved_output_profile(target, getattr(args, "output_profile", None))
    submission = JobSubmission(
        kind='server-cli' if server_cli else getattr(args, "kind", "exec"), project_root=target.project_root,
        project_identity=project_identity,
        target_kind=target.kind, remote_name=target.remote_name, workspace_label=workspace_label,
        argv=tuple(command), deadline_seconds=policy.deadline_seconds, source=source,
        request_id=getattr(args, "request_id", None), parent_job_id=parent_job_id,
        execution_profile=policy.execution_profile, output_profile=output_profile,
        output_profile_definition=(getattr(target, "runtime_policy", {}).get("outputProfiles", {})
                                   .get(output_profile)),
        deadline_source=policy.deadline_source, deadline_reminder=policy.deadline_reminder,
        cwd_relative=getattr(args, "cwd_relative", "."),
        stall_seconds=policy.stall_seconds, cancel_grace_seconds=policy.cancel_grace_seconds,
        cancel_on_stall=policy.cancel_on_stall, cleanup_policy=policy.cleanup_policy,
        execution_policy_provenance=policy.provenance,
        materialization_source_root=getattr(
            args, "materialization_source_root", None),
    )
    if target.kind == "remote":
        if not getattr(args, "remote", None) and not no_source:
            _refuse_non_git_source(args)
        from sandbox.core import _remote
        from sandbox.transports.remote_jobs import RemoteJobTransport
        from sandbox.readiness.gate import require_ready
        transport = RemoteJobTransport(deploy=_remote.deploy_exact_working_tree,
            ssh_run=_remote.ssh_run, remote_lookup=_remote.get_remote,
            remote_sb_path=_remote.remote_sb_path, readiness=require_ready)
        from sandbox.transports.remote_jobs import RemoteJobTransportError
        try:
            accepted = (transport.submit(submission, without_source=True) if no_source
                        else transport.submit(submission))
        except (_remote.RemoteHomeResolutionTimeout, subprocess.TimeoutExpired) as exc:
            _remote_timeout_failure(exc, args, "exec")
        except RemoteJobTransportError as exc:
            from sandbox.application.job_wait import acceptance_unknown_from_error, is_acceptance_unknown
            if not getattr(args, "wait", False) or not is_acceptance_unknown(exc):
                raise
            payload, message = acceptance_unknown_from_error(
                exc, request_id=getattr(args, "request_id", None), remote=target.remote_name)
            if getattr(args, "json", False):
                _emit_json_line(payload)
                raise SystemExit(1)
            _die(message)
        read_state = _remote_status_reader(transport, target.remote_name)
        owner = transport
        interval = 2.0
    else:
        # The next check names the program, which may be the credential.
        require_safe_argv(command)
        _require_local_executable(command, target.project_root,
                                  getattr(args, "cwd_relative", ".") or ".",
                                  as_json=bool(getattr(args, "json", False)))
        from sandbox.workspaces.repository import WorkspaceIndexError
        from sandbox.jobs.server_cli_lineage import ServerCliLineageError
        try:
            accepted = dependencies["job_service"].submit(submission)
        except ServerCliLineageError as exc:
            _server_cli_ancestor_refusal(args, exc.reason)
        except WorkspaceIndexError as exc:
            # A workspace ownership refusal is a typed outcome, not a crash:
            # over SSH a traceback becomes an unreadable transport error.
            if getattr(args, "json", False):
                _emit_json_line({"ok": False, "code": exc.code, "error": str(exc)[:500],
                                 "operation": "job-start", "status": "refused"})
                raise SystemExit(1)
            _die(f"{exc.code}: {exc}")
        read_state = lambda job_id: dependencies["job_service"].get(job_id)
        owner = dependencies["job_service"]
        interval = .2
    waited = bool(getattr(args, "wait", False))
    if waited:
        # Bounded (default 300 s, at most 7200 s): a job still running comes
        # back as status=pending with a resume_cmd and exit 75, never as an
        # open wait.
        from sandbox.application.job_wait import wait_for_receipt
        observer = _job_observer(read_state, owner, interval=interval,
                                 remote=target.remote_name if target.kind == "remote" else None)
        accepted["result"] = wait_for_receipt(
            accepted, observer, budget_seconds=getattr(args, "wait_timeout", None),
            request_id=getattr(args, "request_id", None),
            announce=True)
    if not waited and not server_cli and not remote_receiver:
        # Only the CLI a person runs names the next command. A receipt that
        # goes back to a controller keeps its recorded shape.
        from sandbox.application.job_wait import with_wait_command
        accepted = with_wait_command(
            accepted, target.remote_name if target.kind == "remote" else None)
    if getattr(args, "json", False):
        _emit_json_line(accepted)
    else:
        target_info = accepted.get("target", {})
        target_name = target_info.get("remote") or target_info.get("kind", target.kind)
        deadline = accepted.get("deadline", {})
        print(f"{accepted['job_id']} target={target_name} workspace={accepted.get('workspace', workspace_label)} "
              f"deadline={deadline.get('seconds', policy.deadline_seconds)}s source={deadline.get('source', submission.deadline_source)}")
        if waited:
            result = accepted["result"]
            print(f"{accepted['job_id']} {result.get('lifecycle')} exit={result.get('exit_code')} "
                  f"reason={result.get('termination_reason')}")
            from sandbox.application.job_wait import wait_details_text
            details = wait_details_text(accepted)
            if details:
                print(details)
        elif not server_cli and not remote_receiver:
            from sandbox.application.job_wait import print_wait_command
            print_wait_command(accepted, target.remote_name if target.kind == "remote" else None)
    # --wait reports the job's outcome: exit 0 only when the job (and every
    # followed child) succeeded inside the budget; 75 while it is resumable.
    if waited:
        from sandbox.application.job_wait import wait_failure_exit_code, wait_succeeded
        if accepted["result"].get("lifecycle") != "succeeded" or not wait_succeeded(accepted):
            raise SystemExit(wait_failure_exit_code(accepted))


def _normalize_observation_job_id(args) -> str:
    positional = getattr(args, "job_id", None)
    option = getattr(args, "job_id_option", None)
    if positional and option and positional != option:
        _die("job identifier was provided twice with different values")
    job_id = option or positional
    if not isinstance(job_id, str) or not job_id.strip():
        _die("a job identifier is required (use JOB_ID or --job-id JOB_ID)")
    job_id = job_id.strip()
    if not _JOB_ID_SHAPE.fullmatch(job_id):
        invalid = {
            "ok": False, "code": "invalid_job_id", "retryable": False, "job_id": job_id,
            "error": "job id must be the full 16- or 32-character lowercase hex id",
            "hint": "job ids are not prefix-matched; copy the full id from `./sb job-list --json`",
        }
        if getattr(args, "json", False):
            print(json.dumps(invalid, sort_keys=True))
            raise SystemExit(1)
        _die(f"{invalid['code']}: {invalid['error']}. {invalid['hint']}")
    args.job_id = job_id
    return args.job_id


_JOB_ID_SHAPE = re.compile(r"(?:[a-f0-9]{16}|[a-f0-9]{32})")


def _job_id_argument(value: str) -> str:
    """argparse type: refuse a job-id prefix before any registry or transport call."""
    candidate = value.strip() if isinstance(value, str) else ""
    if not _JOB_ID_SHAPE.fullmatch(candidate):
        raise argparse.ArgumentTypeError(
            "must be the full 16- or 32-character lowercase hex job id; ids are not "
            "prefix-matched (copy it from `./sb job-list --json`)")
    return candidate


@_remote_home_cached
def cmd_job_status(_cfg, args) -> None:
    _normalize_observation_job_id(args)
    # --follow-children implies a bounded wait; a failed first read is then
    # retried inside the budget rather than reported at once.
    waiting = bool(getattr(args, "wait", False) or getattr(args, "follow_children", False))
    if args.remote:
        from sandbox.core import _remote
        from sandbox.transports.remote_jobs import RemoteJobTransport
        transport = RemoteJobTransport(deploy=_remote.deploy_exact_working_tree, ssh_run=_remote.ssh_run,
            remote_lookup=_remote.get_remote, remote_sb_path=_remote.remote_sb_path)
        read_state = _remote_status_reader(transport, args.remote)
        owner, interval = transport, 2.0
        # Waiting reads go through the retrying reader inside the budget.
        result = None if waiting else transport.status(args.remote, args.job_id)
        if not waiting and result.get("code") in {"tailnet_ssh_denied", "tailnet_ssh_check_required",
                                  "remote_ssh_timeout", "remote_home_resolution_timeout"}:
            # The job's state is unobservable, not unknown-but-fine: say why and fail.
            if args.json:
                print(json.dumps(result, sort_keys=True))
                raise SystemExit(1)
            _die(f"{result['code']}: {result['error']} Job {args.job_id} was not observed.")
    else:
        service = durable_job_dependencies()["job_service"]
        owner, interval = service, .2
        read_state = lambda job_id: service.get(job_id)
        try:
            result = digest.attach(read_state(args.job_id), service)
        except JobNotFound:
            missing = _local_job_not_found(args.job_id)
            if args.json:
                print(json.dumps(missing, sort_keys=True))
                raise SystemExit(1)
            _die(f"{missing['code']}: {missing['error']}. {missing['hint']}")
    if waiting:
        from sandbox.application.job_wait import (status_wait_text, wait_failure_exit_code,
                                                  wait_succeeded)
        observer = _job_observer(read_state, owner, remote=args.remote, interval=interval)
        summary = observer.observe(args.job_id, budget_seconds=getattr(args, "max_seconds", None),
                                   follow_children=bool(getattr(args, "follow_children", False)),
                                   first=result)
        print(json.dumps(summary, sort_keys=True) if args.json else status_wait_text(summary))
        if not wait_succeeded(summary):
            raise SystemExit(wait_failure_exit_code(summary))
        return
    from sandbox.jobs.timing import job_timing, timing_text
    result.update(job_timing(result))
    if args.json:
        print(json.dumps({"ok": True, **result}, sort_keys=True))
        return
    target_info = result.get("target") or {"kind": result.get("target_kind"), "remote": result.get("remote_name")}
    target_name = target_info.get("remote") or target_info.get("kind", "unknown")
    workspace = result.get("workspace") or result.get("workspace_label", "unknown")
    deadline = result.get("deadline") or {"seconds": result.get("deadline_seconds"),
                                            "source": result.get("deadline_source")}
    print(f"{result['job_id']} {result['lifecycle']} ({result['health']}) target={target_name} "
          f"workspace={workspace} deadline={deadline.get('seconds')}s source={deadline.get('source')}")
    if timings := timing_text(result):
        print(f"  {timings}")
    if details := digest.status_text(result):
        print(details)
    if files := artifact_store.fetch_hint(result, args.remote):
        print(files)


@_remote_home_cached
def cmd_job_output(_cfg, args) -> None:
    _normalize_observation_job_id(args)
    try:
        max_bytes = normalize_output_page_bytes(getattr(args, "max_bytes", 65536))
        wait_seconds = normalize_output_wait_seconds(getattr(args, "wait_seconds", 0))
    except ValueError as exc:
        if getattr(args, "json", False):
            _emit_json_line({"ok": False, "code": "invalid_output_query", "error": str(exc)})
            raise SystemExit(1)
        _die(str(exc))
    effective_wait_seconds = max(wait_seconds, 1) if getattr(args, "follow", False) else wait_seconds
    from sandbox.application.job_wait import (marked_page, print_page_notes, stop_on_settled,
                                              transport_read)
    if args.remote:
        from sandbox.core import _remote
        from sandbox.transports.remote_jobs import RemoteJobTransport, RemoteJobTransportError
        transport = RemoteJobTransport(deploy=_remote.deploy_exact_working_tree, ssh_run=_remote.ssh_run,
            remote_lookup=_remote.get_remote, remote_sb_path=_remote.remote_sb_path)
        cursor = args.cursor
        while True:
            try:
                result = transport.read_output(args.remote, args.job_id, stream=args.stream, cursor=cursor,
                    offset=getattr(args, "offset", None), tail_bytes=args.tail_bytes,
                    lines=getattr(args, "lines", None), since=getattr(args, "since", None),
                    max_bytes=max_bytes,
                    wait_seconds=effective_wait_seconds,
                    encoding=args.encoding, profile=getattr(args, "profile", "full"))
            except RemoteJobTransportError as exc:
                _remote_job_transport_failure(exc, args, "job-output")
            if args.json: print(json.dumps(marked_page(result), sort_keys=True))
            else:
                if result.get("data"): print(result["data"], end="")
                sys.stdout.flush()
                print_page_notes(result, args, last=not args.follow)
            if not args.follow: return
            try:
                state = transport.status(
                    args.remote, args.job_id,
                    timeout=min(5, max(1, effective_wait_seconds + 2)),
                )
            except RemoteJobTransportError as exc:
                unknown = exc.to_payload(remote=args.remote, operation="job-status")
                unknown.update({
                    "job_id": args.job_id,
                    "follow": "stopped",
                    "recovery": "retry job-status or job-output without --follow",
                })
                if args.json:
                    print(json.dumps(unknown, sort_keys=True))
                else:
                    print(
                        "warning: remote job status became unavailable; follow stopped. "
                        "Retry job-status or job-output without --follow.",
                        file=sys.stderr,
                    )
                return
            if state.get("lifecycle") in {"succeeded", "failed", "timed_out", "cancelled", "interrupted"}: return
            stop_on_settled(state, args)
            cursor = result.get("cursor"); time.sleep(.2)
    service = durable_job_dependencies()["job_service"]
    cursor = args.cursor
    while True:
        try:
            result = service.read_output(args.job_id, OutputQuery(stream=args.stream, cursor=cursor,
                offset=getattr(args, "offset", None), tail_bytes=args.tail_bytes,
                lines=getattr(args, "lines", None), since=getattr(args, "since", None),
                max_bytes=max_bytes,
                wait_seconds=effective_wait_seconds,
                encoding=args.encoding, profile=getattr(args, "profile", "full")))
        except RuntimeError as exc:
            if args.json:
                print(json.dumps({"ok": False, "code": str(exc), "error": str(exc)}, sort_keys=True))
                return
            _die(str(exc))
        if args.json:
            print(json.dumps(result if transport_read(args) else marked_page(result), sort_keys=True))
        else:
            if result["data"]:
                print(result["data"], end="")
            sys.stdout.flush()
            print_page_notes(result, args, last=not args.follow)
        if not args.follow or service.get(args.job_id)["lifecycle"] in {"succeeded", "failed", "timed_out", "cancelled", "interrupted"}:
            return
        cursor = result["cursor"]
        time.sleep(.2)


@_remote_home_cached
def cmd_job_list(_cfg, args) -> None:
    remote_name = getattr(args, "remote", None)
    project_dir = getattr(args, "project_dir", None)
    explicit_identity = getattr(args, "project_identity", None)
    if (explicit_identity is not None
            and not re.fullmatch(r"(?:project:)?[a-f0-9]{64}", explicit_identity)):
        raise ValueError(
            "project identity must be project:<sha256> or a legacy 64-character lowercase SHA-256 digest"
        )
    workspace = getattr(args, "workspace", None)
    active_only = getattr(args, "active_only", False)
    lifecycle = getattr(args, "lifecycle", None)
    category = getattr(args, "kind", None)
    cursor_job_id = getattr(args, "cursor_job_id", None)
    limit = getattr(args, "limit", 50)
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
        raise ValueError("job list limit must be between 1 and 200")
    project_identity = explicit_identity
    # A remote list without a project directory needs no local job service.
    dependencies = (durable_job_dependencies()
                    if not remote_name or (project_identity is None and project_dir) else {})
    if project_identity is None and project_dir:
        target_service = dependencies.get("target_service")
        if target_service is not None:
            try:
                target = target_service.resolve(TargetRequest(
                    project_dir, local=not bool(remote_name), remote=remote_name,
                    workspace=workspace,
                ))
                project_identity = _resolved_project_identity(target)
            except TargetResolutionError as exc:
                _die(f"{exc.code}: {exc}")
        else:
            _die("workspace_identity_unavailable: canonical target resolver is unavailable")
    if remote_name:
        from sandbox.core import _remote
        from sandbox.transports.remote_jobs import RemoteJobTransport, RemoteJobTransportError
        list_options = {
            "limit": limit, "project_identity": project_identity,
            "workspace": workspace, "active_only": active_only,
        }
        if lifecycle:
            list_options["lifecycle"] = lifecycle
        if category:
            list_options["kind"] = category
        if cursor_job_id:
            list_options["cursor_job_id"] = cursor_job_id
        try:
            result = RemoteJobTransport(deploy=_remote.deploy_exact_working_tree, ssh_run=_remote.ssh_run,
                remote_lookup=_remote.get_remote, remote_sb_path=_remote.remote_sb_path).list(
                    remote_name, **list_options)
        except RemoteJobTransportError as exc:
            _remote_job_transport_failure(exc, args, "job-list")
    else:
        query = {"limit": limit}
        if project_identity:
            query["project_identity"] = project_identity
        if workspace:
            query["workspace_label"] = workspace
        if lifecycle:
            query["lifecycle"] = lifecycle
        if category:
            query["kind"] = category
        if cursor_job_id:
            query["cursor_job_id"] = cursor_job_id
        if active_only:
            query["active_only"] = True
        result = dependencies["job_service"].list(query)
    # Repository rows remain internal. Public list responses carry compact
    # summaries and a cursor, with full details available through job-status.
    has_more = None
    slots = None
    if isinstance(result, dict):
        # A remote runtime reports its own scheduler; older runtimes omit it.
        slots = result.get("slots") if isinstance(result.get("slots"), dict) else None
        if result.get("ok") is False:
            _die(str(result.get("error") or result.get("code") or "job list failed"))
        page = result.get("page")
        if isinstance(page, dict) and page.get("schema_version") == 2:
            has_more = page.get("has_more")
            if has_more is not None and type(has_more) is not bool:
                _die("job list returned invalid completeness metadata")
        result = result.get("jobs")
    if not isinstance(result, list) or any(not isinstance(item, dict) for item in result):
        _die("job list returned an invalid page")
    if active_only:
        result = [item for item in result if item.get("lifecycle") in {
            "accepted", "queued", "running", "cancelling"}]
    if not remote_name:
        has_more = False
        if len(result) == limit:
            following = {**query, "limit": 1, "cursor_job_id": result[-1]["job_id"]}
            has_more = bool(dependencies["job_service"].list(following))
    from sandbox.jobs.listing import job_page
    envelope = job_page(result, limit=limit, has_more=has_more)
    if not remote_name:
        scheduler = getattr(dependencies["job_service"], "scheduler", None)
        slots = scheduler.capacity() if scheduler is not None else None
    if slots is not None:
        from sandbox.jobs.listing import job_slots
        envelope["slots"] = job_slots(slots)
    if getattr(args, "json", False):
        print(json.dumps(envelope, sort_keys=True))
    else:
        from sandbox.jobs.timing import timing_text
        for item in envelope["jobs"]:
            print(f"{item['job_id']} {item['lifecycle']} {item['workspace_label']}  {timing_text(item)}".rstrip())
        if envelope["page"]["next_cursor"]:
            print("Next: --cursor-job-id " + envelope["page"]["next_cursor"])
        if envelope.get("slots") is not None:
            from sandbox.jobs.scheduler import capacity_line
            print(capacity_line(envelope["slots"]))


@_remote_home_cached
def cmd_job_cancel(_cfg, args) -> None:
    try:
        if args.remote:
            from sandbox.core import _remote
            from sandbox.transports.remote_jobs import RemoteJobTransport, RemoteJobTransportError
            result = RemoteJobTransport(deploy=_remote.deploy_exact_working_tree, ssh_run=_remote.ssh_run,
                remote_lookup=_remote.get_remote, remote_sb_path=_remote.remote_sb_path).cancel(args.remote, args.job_id, force=args.force)
        else:
            result = durable_job_dependencies()["job_service"].cancel(args.job_id, force=args.force)
    except RuntimeError as exc:
        # The controller answered: the job already finished. That is a final,
        # non-retryable outcome, not an unknown transport failure. A current
        # remote says so with its typed code; an older one only in its text.
        if (str(exc).endswith("already_terminal")
                or getattr(exc, "code", None) == "already_terminal"
                or getattr(exc, "remote_code", None) == "already_terminal"):
            if args.json:
                _emit_json_line({"ok": False, "code": "already_terminal", "job_id": args.job_id,
                                 "operation": "job-cancel", "retryable": False,
                                 "status": "terminal",
                                 "error": "job already finished; nothing to cancel"})
                raise SystemExit(1)
            _die(f"{args.job_id} already finished; nothing to cancel")
        if args.remote and isinstance(exc, RemoteJobTransportError):
            _remote_job_transport_failure(exc, args, "job-cancel")
        _die(str(exc))
    print(json.dumps(result, sort_keys=True) if args.json else f"{result['job_id']} cancelling")


@_remote_home_cached
def cmd_job_retry(_cfg, args) -> None:
    if args.remote:
        from sandbox.core import _remote
        from sandbox.transports.remote_jobs import RemoteJobTransport
        result = RemoteJobTransport(deploy=_remote.deploy_exact_working_tree, ssh_run=_remote.ssh_run,
            remote_lookup=_remote.get_remote, remote_sb_path=_remote.remote_sb_path).retry(args.remote, args.job_id, request_id=args.request_id)
    else:
        result = durable_job_dependencies()["job_service"].retry(args.job_id, request_id=args.request_id)
    from sandbox.application.job_wait import print_wait_command, with_wait_command
    if args.remote:
        # A local --json retry may be answering a controller; leave it alone.
        result = with_wait_command(result, args.remote)
    print(json.dumps(result, sort_keys=True) if args.json else result["job_id"])
    if not args.json:
        print_wait_command(result, args.remote)


@_remote_home_cached
def cmd_job_cleanup(_cfg, args) -> None:
    if not args.confirm:
        _die("job cleanup requires --yes")
    selected = args.logs or args.artifacts or args.metrics
    options = {"logs": args.logs or not selected, "artifacts": args.artifacts or not selected,
               "metrics": args.metrics or not selected}
    if args.remote:
        from sandbox.core import _remote
        from sandbox.transports.remote_jobs import RemoteJobTransport
        result = RemoteJobTransport(deploy=_remote.deploy_exact_working_tree, ssh_run=_remote.ssh_run,
            remote_lookup=_remote.get_remote, remote_sb_path=_remote.remote_sb_path).cleanup(args.remote, args.job_id, **options)
    else:
        result = durable_job_dependencies()["job_service"].cleanup(args.job_id, **options)
    print(json.dumps(result, sort_keys=True) if args.json else f"{result['job_id']} cleanup={result['cleanup_state']}")


@_remote_home_cached
def cmd_job_metrics(_cfg, args) -> None:
    if args.remote:
        from sandbox.core import _remote
        from sandbox.transports.remote_jobs import RemoteJobTransport, RemoteJobTransportError
        try:
            result = RemoteJobTransport(deploy=_remote.deploy_exact_working_tree, ssh_run=_remote.ssh_run,
                remote_lookup=_remote.get_remote, remote_sb_path=_remote.remote_sb_path).metrics(
                    args.remote, args.job_id, limit=args.limit)
        except RemoteJobTransportError as exc:
            _remote_job_transport_failure(exc, args, "job-metrics")
    else:
        result = durable_job_dependencies()["job_service"].read_metrics(args.job_id, limit=args.limit)
    if args.json:
        _emit_json_line(result)
    elif not result["ok"]:
        _die(f"{result['code']}: {result['error']}")
    else:
        for item in result["samples"]:
            print(json.dumps(item, sort_keys=True))
    if not result["ok"]:
        raise SystemExit(1)


@_remote_home_cached
def cmd_job_artifacts(_cfg, args) -> None:
    if args.remote:
        from sandbox.core import _remote
        from sandbox.transports.remote_jobs import RemoteJobTransport
        result = RemoteJobTransport(deploy=_remote.deploy_exact_working_tree, ssh_run=_remote.ssh_run,
            remote_lookup=_remote.get_remote, remote_sb_path=_remote.remote_sb_path).artifacts(args.remote, args.job_id)
    else:
        result = {"ok": True, "artifacts": durable_job_dependencies()["job_service"].list_artifacts(args.job_id)}
    print(json.dumps(result, sort_keys=True) if args.json else "\n".join(
        f"{item['artifact_id']} " + (artifact_store.why_unavailable(item)
                                     or f"{item['display_name']} {item['size_bytes']} bytes")
        for item in result.get("artifacts", ())))


@_remote_home_cached
def cmd_job_artifact_get(_cfg, args) -> None:
    query = ArtifactQuery(artifact_id=args.artifact_id, offset=args.offset,
                          max_bytes=args.max_bytes, encoding="base64")
    if args.output_file and query.offset:
        raise Refusal("invalid_artifact_query", "--offset cannot be combined with --output-file")
    transport = None
    service = None
    if args.remote:
        from sandbox.core import _remote
        from sandbox.transports.remote_jobs import RemoteJobTransport
        transport = RemoteJobTransport(deploy=_remote.deploy_exact_working_tree, ssh_run=_remote.ssh_run,
            remote_lookup=_remote.get_remote, remote_sb_path=_remote.remote_sb_path)
        artifacts = transport.artifacts(args.remote, args.job_id).get("artifacts", ())
    else:
        service = durable_job_dependencies()["job_service"]
        artifacts = service.list_artifacts(args.job_id)
    metadata = next((item for item in artifacts if item.get("artifact_id") == args.artifact_id), None)
    if metadata is None:
        raise ArtifactNotFound(args.job_id, args.artifact_id)
    artifact_store.require_available(metadata)

    if args.output_file:
        from sandbox.transports.artifact_transfer import ArtifactTransferError, download_artifact_file

        def fetch(offset: int) -> bytes:
            if transport is not None:
                return transport.artifact_file_chunk(args.remote, args.job_id, args.artifact_id,
                    offset=offset, max_bytes=query.max_bytes, size_bytes=metadata["size_bytes"],
                    sha256=metadata["sha256"])
            return service.get_artifact(args.job_id, args.artifact_id,
                                        offset=offset, max_bytes=query.max_bytes)

        try:
            download_artifact_file(args.output_file, metadata, fetch)
        except ArtifactTransferError as exc:
            _die(str(exc))
        return

    offset = query.offset
    if transport is not None:
        result = transport.artifact_get(args.remote, args.job_id, args.artifact_id,
                                        offset=offset, max_bytes=query.max_bytes)
    else:
        data = service.get_artifact(args.job_id, args.artifact_id,
                                    offset=offset, max_bytes=query.max_bytes)
        result = {"ok": True, "job_id": args.job_id, "artifact_id": args.artifact_id,
                  "offset": offset, "data": base64.b64encode(data).decode(),
                  "bytes_read": len(data), "encoding": "base64",
                  "size_bytes": metadata["size_bytes"], "sha256": metadata["sha256"],
                  "next_offset": offset + len(data),
                  "has_more": offset + len(data) < metadata["size_bytes"]}
    result.setdefault("size_bytes", metadata["size_bytes"])
    result.setdefault("sha256", metadata["sha256"])
    result.setdefault("status", metadata.get("status", "available"))
    result.setdefault("next_offset", args.offset + result.get("bytes_read", 0))
    result.setdefault("has_more", result["next_offset"] < metadata["size_bytes"])
    if args.json:
        print(json.dumps(result, sort_keys=True))
    else:
        print(f"{result['artifact_id']} {result['bytes_read']} bytes")


@_remote_home_cached
@_typed_refusals("job_reconcile_refused")
def cmd_job_reconcile(_cfg, args) -> None:
    job_id = getattr(args, "job_id", None)
    confirm = getattr(args, "confirm", False)
    expected = getattr(args, "expected_plan", None)
    scoped = job_id is not None
    if (not scoped and (confirm or expected is not None)) or (scoped and args.limit != 200):
        raise ValueError("exact exec recovery cannot be combined with global reconciliation options")
    if scoped:
        from sandbox.jobs.models import validate_job_id
        validate_job_id(job_id)
        if (confirm != (expected is not None) or (expected is not None
                and re.fullmatch(r"sha256:[0-9a-f]{64}", expected) is None)):
            raise ValueError("--confirm requires --expected-plan from the exact job recovery plan")
        if args.remote:
            from sandbox.core import _remote
            from sandbox.transports.remote_jobs import RemoteJobTransport
            argv = ["job-reconcile", "--job-id", job_id]
            if confirm:
                argv.extend(["--confirm", "--expected-plan", expected])
            result = RemoteJobTransport(deploy=_remote.deploy_exact_working_tree,
                ssh_run=_remote.ssh_run, remote_lookup=_remote.get_remote,
                remote_sb_path=_remote.remote_sb_path).control(args.remote, argv)
        else:
            from sandbox.application.server_cli_exec_recovery import reconcile_exec_lease
            result = reconcile_exec_lease(job_id, confirm=confirm, expected_plan=expected)
        print(json.dumps(result, sort_keys=True))
        return
    if args.remote:
        from sandbox.core import _remote
        from sandbox.transports.remote_jobs import RemoteJobTransport
        result = RemoteJobTransport(
            deploy=_remote.deploy_exact_working_tree,
            ssh_run=_remote.ssh_run,
            remote_lookup=_remote.get_remote,
            remote_sb_path=_remote.remote_sb_path,
        ).control(args.remote, ["job-reconcile", "--limit", str(args.limit)])
    else:
        # The sweep runs here, inline, so its removals and failures are the
        # ones reported; the detached startup sweep is skipped.
        service = durable_job_dependencies(exec_startup_sweep=False)["job_service"]
        result = service.reconcile_startup(limit=args.limit)
        # Exec containers whose jobs ended or are unknown here (exec_reaper).
        from sandbox.jobs import exec_reaper
        exec_reaper.reconcile_into(result, service.repository)
    if args.json:
        print(json.dumps(result, sort_keys=True))
    else:
        print(f"interrupted={len(result['interrupted'])} released={len(result['released_leases'])}")


@_remote_home_cached
def cmd_declared_test_plan(_cfg, args) -> None:
    """Submit one configured multi-step test plan as durable matrix children."""
    dependencies = durable_job_dependencies()
    try:
        target = dependencies["target_service"].resolve(TargetRequest(
            args.project_dir, local=args.local, remote=args.remote,
            required_capability="job.exec" if not args.local else None))
    except TargetResolutionError as exc:
        from sandbox.readiness.errors import raise_registration_refusal
        raise_registration_refusal(exc)
        _die(f"{exc.code}: {exc}")
    runtime = getattr(target, "runtime_policy", {}) or {}
    plans = runtime.get("testPlans", {})
    plan = plans.get(args.plan)
    if not isinstance(plan, dict):
        _die(f"unknown declared test plan {args.plan!r}")
    profile_name = plan.get("executionProfile", runtime.get("executionProfile", "exec"))
    output_profile = getattr(args, "output_profile", None) or plan.get(
        "outputProfile", runtime.get("outputProfile", "smart"))
    if output_profile not in runtime.get("outputProfiles", {}):
        _die(f"declared test plan {args.plan!r} references unknown output profile {output_profile!r}")
    policy = _resolved_execution_policy(target, type("PolicyArgs", (), {
        "execution_policy_json": None, "profile": profile_name,
        "timeout": getattr(args, "timeout", None), "stall_seconds": None,
        "cancel_grace_seconds": None, "cancel_on_stall": None, "cleanup_policy": None,
    })())
    if getattr(args, "timeout", None) is None:
        policy = replace(
            policy, deadline_source=f"plan:{args.plan}",
            deadline_reminder=(f"deadline supplied by plan:{args.plan}; "
                               "pass an explicit timeout to override it"),
            provenance={**policy.provenance, "deadline": "plan"},
        )
    raw_steps = plan.get("steps", [])
    if not isinstance(raw_steps, list) or not raw_steps:
        _die(f"declared test plan {args.plan!r} has no steps")
    labels = {}
    for step in raw_steps:
        if not isinstance(step, dict) or not isinstance(step.get("id"), str):
            _die(f"declared test plan {args.plan!r} has an invalid step")
        label = step.get("workspace") or f"{args.plan}-{step['id']}"
        if not isinstance(label, str) or len(label) > 64 or not label:
            _die(f"declared test plan {args.plan!r} has an invalid workspace label")
        if step["id"] in labels or label in labels.values():
            _die(f"declared test plan {args.plan!r} has duplicate step/workspace labels")
        labels[step["id"]] = label
    max_parallel = plan.get("maxParallel", runtime.get("maxParallel", 1))
    if isinstance(max_parallel, bool) or not isinstance(max_parallel, int) or not 1 <= max_parallel <= 64:
        _die(f"declared test plan {args.plan!r} has an invalid maxParallel")
    source = _source_identity(target.project_root)
    project_identity = getattr(args, "project_identity", None) or _resolved_project_identity(target)
    submissions = []
    for index, step in enumerate(raw_steps):
        argv = step.get("argv")
        if not isinstance(argv, list) or not argv or any(not isinstance(item, str) or not item for item in argv):
            _die(f"declared test plan {args.plan!r} step {step['id']!r} has an invalid argv")
        needs = step.get("needs", [])
        if not isinstance(needs, list) or any(not isinstance(item, str) or item not in labels for item in needs):
            _die(f"declared test plan {args.plan!r} step {step['id']!r} has an unknown dependency")
        dependencies_by_label = [labels[item] for item in needs]
        # Steps run independently only when configuration opts in. Otherwise
        # preserve declared order as an explicit durable edge.
        if not step.get("parallelSafe", False) and index:
            dependencies_by_label.append(labels[raw_steps[index - 1]["id"]])
        # A plan-level cap adds stable backwards-only edges, allowing the
        # scheduler to enforce the cap without an unbounded local coordinator.
        if index >= max_parallel:
            dependencies_by_label.append(labels[raw_steps[index - max_parallel]["id"]])
        artifacts = step.get("artifacts", [])
        if not isinstance(artifacts, list) or any(not isinstance(item, str) or not item for item in artifacts):
            _die(f"declared test plan {args.plan!r} step {step['id']!r} has invalid artifacts")
        submissions.append(JobSubmission(
            "test", target.project_root, project_identity, target.kind, labels[step["id"]], tuple(argv), policy.deadline_seconds,
            source, remote_name=target.remote_name, workspace_mode="isolated",
            output_profile=output_profile, execution_profile=policy.execution_profile,
            deadline_source=policy.deadline_source, deadline_reminder=policy.deadline_reminder,
            stall_seconds=policy.stall_seconds, cancel_grace_seconds=policy.cancel_grace_seconds,
            cancel_on_stall=policy.cancel_on_stall, cleanup_policy=policy.cleanup_policy,
            execution_policy_provenance=policy.provenance,
            depends_on=tuple(dict.fromkeys(dependencies_by_label)),
            artifact_paths=tuple(artifacts),
        ))
    if target.kind == "remote":
        from sandbox.core import _remote
        from sandbox.transports.remote_jobs import RemoteJobTransport
        from sandbox.readiness.gate import require_ready
        result = RemoteJobTransport(deploy=_remote.deploy_exact_working_tree, ssh_run=_remote.ssh_run,
            remote_lookup=_remote.get_remote, remote_sb_path=_remote.remote_sb_path, readiness=require_ready).submit_many(submissions)
    else:
        result = dependencies["job_service"].submit_matrix(submissions)
    result = {**result, "plan": args.plan,
              "target": {"kind": target.kind, "remote": target.remote_name},
              "deadline": {"seconds": policy.deadline_seconds, "source": policy.deadline_source,
                           "reminder": policy.deadline_reminder}}
    from sandbox.application.job_wait import print_wait_command, with_wait_command
    result = with_wait_command(result, target.remote_name)
    if args.json:
        print(json.dumps(result, sort_keys=True))
    else:
        print(result.get("parent_job_id", ""))
        print_wait_command(result, target.remote_name)


def cmd_job_retention(_cfg, args) -> None:
    result = durable_job_dependencies()["job_service"].retention_sweep(
        retention_days=args.retention_days, limit=args.limit,
        storage_pressure=args.storage_pressure,
        cursor_job_id=getattr(args, "cursor_job_id", None))
    if args.json:
        print(json.dumps(result, sort_keys=True))
    else:
        cursor_part = f" cursor={result.get('cursor')}" if result.get("cursor") else ""
        truncated_part = " truncated=true" if result.get("truncated") else ""
        print(f"cleaned={len(result['cleaned'])} retention_days={result['retention_days']}{cursor_part}{truncated_part}")


@_remote_home_cached
def cmd_job_matrix(_cfg, args) -> None:
    command = list(args.command or ())
    if command[:1] == ["--"]: command = command[1:]
    if not args.spec_json and (not args.workspace or not command):
        _die("usage: ./sb job-matrix --workspace LABEL [--workspace LABEL] -- <argv...>")
    # The remote transport uses deterministic sibling workspaces of the exact
    # deployment path. The resolved config root can differ (for example when
    # a copied checkout retains a Git worktree pointer), so retain the
    # explicitly declared deployment boundary for validating those children.
    declared_project_root = Path(args.project_dir).expanduser().resolve()
    dependencies = durable_job_dependencies()
    try:
        target = dependencies["target_service"].resolve(TargetRequest(args.project_dir, local=args.local,
            remote=args.remote, required_capability="job.exec" if args.remote else None))
    except TargetResolutionError as exc:
        from sandbox.readiness.errors import raise_registration_refusal
        raise_registration_refusal(exc)
        _die(f"{exc.code}: {exc}")
    source = _source_identity(target.project_root)
    project_identity = _resolved_project_identity(target)
    if args.spec_json:
        try:
            decoded = base64.b64decode(args.spec_json.encode(), validate=True).decode()
            specs = json.loads(decoded)
            if not isinstance(specs, list) or not specs:
                raise ValueError("matrix plan must be a non-empty list")
        except Exception as exc:
            _die(f"invalid matrix submission plan: {exc}")
        submissions = []
        difference_by_workspace = {}
        for item in specs:
            if not isinstance(item, dict):
                _die("invalid matrix submission plan entry")
            try:
                project_root = target.project_root
                if item.get("project_dir"):
                    project_root = str(Path(item["project_dir"]).expanduser().resolve())
                    deployed_root = declared_project_root
                    candidate_root = Path(project_root)
                    # Remote matrix workspaces are deterministic sibling
                    # copies (`<deploy>-workspace-<hash>`), not descendants:
                    # the shape keeps them valid project slugs while ensuring
                    # they cannot escape the exact deployed source tree.
                    isolated_sibling = (
                        candidate_root.parent == deployed_root.parent and
                        candidate_root.name.startswith(deployed_root.name + "-workspace-")
                    )
                    if deployed_root not in candidate_root.parents and not isolated_sibling:
                        raise ValueError("matrix project directory must remain under the deployed project")
                policy_target = type("PolicyTarget", (), {
                    "runtime_policy": getattr(target, "runtime_policy", None),
                    "workspace_label": item.get("workspace"),
                })()
                if "execution_policy" in item:
                    from sandbox.config.runtime import execution_policy_from_wire
                    policy = execution_policy_from_wire(item["execution_policy"])
                else:
                    policy = _resolved_execution_policy(policy_target, type("PolicyArgs", (), {
                        "execution_policy_json": None,
                        "profile": item.get("execution_profile"),
                        "timeout": item.get("timeout", args.timeout),
                        "stall_seconds": item.get("stall_seconds"),
                        "cancel_grace_seconds": item.get("cancel_grace_seconds"),
                        "cancel_on_stall": item.get("cancel_on_stall"),
                        "cleanup_policy": item.get("cleanup_policy"),
                    })())
                submissions.append(JobSubmission(
                    kind=item.get("kind", "test"), project_root=project_root,
                    project_identity=item.get("project_identity", project_identity), target_kind=target.kind,
                    remote_name=target.remote_name, workspace_label=item["workspace"],
                    argv=tuple(item["argv"]), deadline_seconds=policy.deadline_seconds,
                    source=SourceIdentity(**item.get("source", {"identity": source.identity})),
                    workspace_mode=item.get("workspace_mode", "isolated"),
                    cwd_relative=item.get("cwd_relative", "."),
                    execution_profile=policy.execution_profile,
                    # Resolved like a plain matrix: an entry may leave it out.
                    output_profile=_resolved_output_profile(
                        policy_target, item.get("output_profile", args.output_profile)),
                    deadline_source=policy.deadline_source, deadline_reminder=policy.deadline_reminder,
                    stall_seconds=policy.stall_seconds, cancel_grace_seconds=policy.cancel_grace_seconds,
                    cancel_on_stall=policy.cancel_on_stall, cleanup_policy=policy.cleanup_policy,
                    execution_policy_provenance=policy.provenance,
                    environment_keys=tuple(item.get("environment_keys", ())),
                    request_id=item.get("request_id"),
                    depends_on=tuple(item.get("depends_on", ())),
                    failure_policy=item.get("failure_policy", "fail-fast"),
                    artifact_paths=tuple(item.get("artifact_paths", ())),
                    compatibility_differences=tuple(item.get("compatibility_differences", ())),
                    materialization_source_root=item.get(
                        "materialization_source_root"),
                ))
                difference_by_workspace[item["workspace"]] = tuple(item.get("compatibility_differences", ()))
            except (KeyError, TypeError, ValueError) as exc:
                _die(f"invalid matrix submission plan entry: {exc}")
    else:
        submissions = []
        for workspace in args.workspace:
            policy_target = type("PolicyTarget", (), {
                "runtime_policy": getattr(target, "runtime_policy", None), "workspace_label": workspace,
            })()
            policy = _resolved_execution_policy(policy_target, args)
            output_profile = _resolved_output_profile(policy_target, getattr(args, "output_profile", None))
            submissions.append(JobSubmission(
                "test", target.project_root, project_identity, target.kind, workspace, tuple(command),
                policy.deadline_seconds, source, remote_name=target.remote_name, workspace_mode="isolated",
                execution_profile=policy.execution_profile, output_profile=output_profile,
                output_profile_definition=(getattr(target, "runtime_policy", {}).get("outputProfiles", {})
                                           .get(output_profile)), deadline_source=policy.deadline_source,
                deadline_reminder=policy.deadline_reminder, stall_seconds=policy.stall_seconds,
                cancel_grace_seconds=policy.cancel_grace_seconds,
                cancel_on_stall=policy.cancel_on_stall, cleanup_policy=policy.cleanup_policy,
                execution_policy_provenance=policy.provenance))
        difference_by_workspace = {}
    if target.kind == "remote":
        from sandbox.core import _remote
        from sandbox.transports.remote_jobs import RemoteJobTransport
        from sandbox.readiness.gate import require_ready
        transport = RemoteJobTransport(deploy=_remote.deploy_exact_working_tree, ssh_run=_remote.ssh_run,
            remote_lookup=_remote.get_remote, remote_sb_path=_remote.remote_sb_path, readiness=require_ready)
        result = transport.submit_many(submissions)
    else:
        result = dependencies["job_service"].submit_matrix(
            submissions, allow_project_variants=bool(args.spec_json))
    if args.spec_json and target.kind != "remote" and result.get("parent_job_id"):
        accepted_children = result.get("children", ())
        for accepted in accepted_children:
            differences = difference_by_workspace.get(accepted.get("workspace"), ())
            if differences:
                dependencies["job_service"].repository.record_compatibility_differences(
                    accepted["job_id"], list(differences))
    from sandbox.application.job_wait import print_wait_command, with_wait_command
    if target.kind == "remote":
        result = with_wait_command(result, target.remote_name)
    if args.json: print(json.dumps(result, sort_keys=True))
    else:
        for child in result["children"]: print(child["job_id"])
        print_wait_command(result, target.remote_name if target.kind == "remote" else None)


def _remote_control_predispatch(args) -> bool:
    """A --remote control command needs no local Compose files or legacy env, and it
    must keep working when the local disk is full, because that is when it is needed."""
    return bool(getattr(args, "remote", None))


def _exec_recovery_preconfiguration(args) -> bool:
    # Exact recovery must not enter config migration/writers, even on the
    # selected server where --remote is intentionally absent.
    if (getattr(args, "job_id", None) is not None
            or getattr(args, "expected_plan", None) is not None
            or getattr(args, "confirm", False)):
        cmd_job_reconcile({}, args)
        return True
    return False


register_specs((
    CommandSpec("job-start", cmd_job_start, configure=configure_start_parser, owner=__name__, scope="global"),
    CommandSpec("job-status", cmd_job_status, configure=configure_status_parser, owner=__name__, scope="global", predispatch_policy=_remote_control_predispatch),
    CommandSpec("job-output", cmd_job_output, configure=configure_output_parser, owner=__name__, scope="global", predispatch_policy=_remote_control_predispatch),
    CommandSpec("job-list", cmd_job_list, configure=configure_list_parser, owner=__name__, scope="global", predispatch_policy=_remote_control_predispatch),
    CommandSpec("job-cancel", cmd_job_cancel, configure=configure_cancel_parser, owner=__name__, scope="global", predispatch_policy=_remote_control_predispatch),
    CommandSpec("job-retry", cmd_job_retry, configure=configure_retry_parser, owner=__name__, scope="global", predispatch_policy=_remote_control_predispatch),
    CommandSpec("job-cleanup", cmd_job_cleanup, configure=configure_cleanup_parser, owner=__name__, scope="global", predispatch_policy=_remote_control_predispatch),
    CommandSpec("job-metrics", cmd_job_metrics, configure=configure_metrics_parser, owner=__name__, scope="global", predispatch_policy=_remote_control_predispatch),
    CommandSpec("job-artifacts", cmd_job_artifacts, configure=configure_artifacts_parser, owner=__name__, scope="global", predispatch_policy=_remote_control_predispatch),
    CommandSpec("job-artifact-get", cmd_job_artifact_get, configure=configure_artifact_get_parser, owner=__name__, scope="global", predispatch_policy=_remote_control_predispatch),
    CommandSpec("job-reconcile", cmd_job_reconcile, configure=configure_reconcile_parser, owner=__name__, scope="global", predispatch_policy=_remote_control_predispatch, preconfiguration_dispatch=_exec_recovery_preconfiguration),
    CommandSpec("job-retention", cmd_job_retention, configure=configure_retention_parser, owner=__name__, scope="global"),
    CommandSpec("job-matrix", cmd_job_matrix, configure=configure_matrix_parser, owner=__name__, scope="global"),
))
