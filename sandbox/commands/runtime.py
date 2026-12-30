"""CLI-first runtime operations shared by non-WordPress Compose projects."""

from __future__ import annotations

import json
import time
import argparse
import re
import shlex
import shutil
import sys
from pathlib import Path

from sandbox.application.context import preflight_instance_capability, runtime_service
from sandbox.core import _core, die, resolve_registered_instance
from sandbox.registry import CommandSpec, register_specs
from sandbox.runtimes.base import ExecutionRequest, OperationError, OperationRequest


_GUIDES = {
    "compose": (
        ("init", "./sb init --type compose",
         "Write/validate a reviewable Compose descriptor and print the ensure next step."),
        ("ensure", "./sb ensure", "Create, start, or reconcile the declared project."),
        ("status", "./sb status",
         "Inspect the declared runtime after init/ensure; unregistered projects get a bootstrap hint."),
        ("logs", "./sb logs", "Read service logs."),
        ("exec", "./sb exec [--local|--remote <name>] --workspace <name> --timeout <seconds> "
         "--detach --request-id <stable-id> -- <argv...>",
         "Run a durable job; a configured remote is the default and --local is explicit."),
        ("test", "./sb test <declared-mode> [--local] --timeout <seconds>",
         "Run the declared test command with a configured remote by default."),
        ("jobs", "./sb job-status <job-id> && ./sb job-output <job-id>",
         "Inspect durable retained output after a disconnected caller resumes."),
        ("deploy", "./sb deploy --remote <name> --ensure --expose", "Deploy to a provisioned remote."),
    ),
    "wordpress": (
        ("init", "./sb init", "Create a local WordPress project instance."),
        ("ensure", "./sb ensure", "Start or reconcile the local instance."),
        ("status", "./sb status",
         "Inspect the declared runtime after init/ensure; unregistered projects get a bootstrap hint."),
        ("wp", "./sb wp [--remote <name>] --timeout 60 -- <wp-cli args...>",
         "Run bounded WP-CLI locally or against an existing deployed remote instance; use --async for long work."),
        ("exec", "./sb exec [--local|--remote <name>] --timeout <seconds> -- <argv...>",
         "Run argv in the WordPress wp service; use --detach with --request-id for a durable job."),
        ("test", "./sb test [--local] --timeout <seconds>",
         "Run the configured test mode with a configured remote by default."),
        ("jobs", "./sb job-status <job-id> && ./sb job-output <job-id>",
         "Inspect durable retained output after a disconnected caller resumes."),
        ("deploy", "./sb deploy --remote <name> --ensure --expose", "Deploy to a provisioned remote."),
    ),
}

# `sb guide` intent groups.  Each recipe is (command, purpose, search keywords).
# Project-kind commands from _GUIDES join the group named in _GUIDE_KIND_INTENT;
# the rest land in Local Dev.  `sb guide --search` matches every field here.
_GUIDE_INTENTS = (
    ("discover", "Discover / Inventory", (
        ("./sb guide --search <keyword>",
         "Find the 1-line recipe for a task.",
         "help find search how recipe"),
        ("./sb remote list --json", "List registered remotes.", "remotes vps server inventory"),
        ("./sb instances --json", "List local instances with status and ports.",
         "instance inventory local"),
        ("./sb instances --remote <R> --json", "List instances on a remote.",
         "instance inventory"),
        ("./sb host stack list --remote <R> --json", "List the hosted stacks recorded on a remote.",
         "stacks hosted inventory"),
        ("./sb host stack list --remote <R> --query <text> --json",
         "Filter stacks (also host status --all) by slug, project, hostname or URL text.",
         "stacks hosted inventory query filter find"),
        ("./sb workspace list --remote <R> --json", "List remote workspaces (read-only).",
         "workspaces inventory"),
        ("./sb job-list --remote <R> --active-only --json", "List running durable jobs on a remote.",
         "jobs inventory running"),
    )),
    ("run-tests", "Run Tests And Checks", (
        ("./sb run --remote <R> --php 8.3 --install -- vendor/bin/phpunit",
         "Test the current files, committed or not, in a throwaway container and wait for a short result "
         "(--node 22; --step NAME=COMMAND for several side by side; exit 75 = run the printed command). "
         "Files the run makes are not kept: name them with --get PATH.",
         "run test tests check phpunit vitest lint build quick container uncommitted worktree"),
    )),
    ("local-dev", "Local Dev", (
        ("./sb snapshot <name>", "Save DB + uploads before a risky change.",
         "snapshot backup save"),
        ("./sb restore <name>", "Restore a saved snapshot (resets the DB first).",
         "snapshot restore rollback"),
        ("./sb apply --project-dir .", "Reconcile a live instance to its config in place.",
         "reconcile config update"),
        ("./sb open mail", "Open the local instance's mail inbox (Mailpit).",
         "mail email inbox mailpit"),
    )),
    ("remote-jobs", "Remote Jobs", (
        ("./sb job-status <id> --remote <R> --wait --follow-children",
         "Wait up to 300 s for a job and its children (exit 75 = still pending: run it again, never resubmit).",
         "wait poll follow children nested job pending"),
        ("./sb job-status <id> --remote <R> --wait --max-seconds <time limit> --follow-children",
         "The same wait as one background command, for a long job (at most 7200 s).",
         "wait long background job"),
        ("./sb job-start --remote <R> --wait -- <argv...>",
         "Submit and wait up to 300 s; needs a git checkout with a commit (--project-dir <git-repo>); exit 75 = pending: run resume_cmd. "
         "The next job in the same workspace does not keep the files this one made.",
         "wait timeout pending job start submit git checkout"),
        ("./sb job-start --remote <R> --no-source --wait -- <argv...>",
         "Run a command on the server that needs no project files: nothing is uploaded and --project-dir needs no Git.",
         "server command host status no upload no source no git"),
        ("./sb job-status <id> --remote <R> --json", "Read one durable job's lifecycle.",
         "job poll state"),
        ("./sb job-artifact-get <child-id> <artifact-id> --remote <R> --output-file <file>",
         "Fetch a file a job made, whole: declare it in a test plan step's artifacts, run `./sb test matrix --plan <plan>`, "
         "then list ids with job-artifacts. A failed, timed out or cancelled job keeps its files too. Never print base64: job-output may remove parts of it.",
         "fetch download copy file image base64 artifact"),
        ("./sb job-output <id> --remote <R> --stream stderr --tail-bytes 8192 --wait-seconds 20 --json",
         "Read bounded retained job output.", "job output logs tail wait"),
        ("./sb ci run .github/workflows/<file>.yml --remote <R> --workspace ci-run --timeout 1200 --json",
         "Run a GitHub Actions workflow as durable remote jobs.", "ci workflow actions github"),
    )),
    ("hosted-stacks", "Hosted Stacks", (
        ("./sb host stack list --remote <R> --json", "List stacks on a remote.",
         "stacks hosted inventory"),
        ("./sb host stack up --remote <R> --template sandbox.hosting.yml --name <slug> --confirm --wait --json",
         "Deploy a per-slug stack from a committed template and wait for the result (--plan previews).",
         "deploy create start hosted"),
        ("./sb host stack down --remote <R> --name <slug> --confirm",
         "Stop and remove one stack.", "stop teardown hosted"),
        ("./sb host follow kick --remote <R> --name <slug> --wait",
         "After a push: build the new commits of a followed stack now and wait for the result, instead of polling follow status (exit 75 = run the printed wait_cmd).",
         "follow push branch rebuild deploy wait status poll hosted"),
        ("./sb host logs --remote <R> --name <slug>",
         "Read a stack's recent service logs (add --service <svc> for one service).",
         "logs debug hosted"),
        ("./sb host exec -n --remote <R> --name <slug> --service mailpit -- "
         "wget -qO- 'http://127.0.0.1:8025/api/v1/messages?limit=5'",
         "List the newest mail a hosted stack caught in its Mailpit service.",
         "mail email inbox mailpit hosted stack"),
        ("./sb host share create --remote <R> --stack <slug> --json",
         "Make a share link for a private stack.", "share link private hosted"),
    )),
    ("exec-debug", "Exec / Debug", (
        ("./sb host exec -n --remote <R> --name <slug> --service <svc> -- <cmd>",
         "Run one command in a hosted stack service. -n: read no stdin; leave it out to pipe input in.",
         "run shell command hosted stack stdin"),
        ("./sb wp --remote <R> --project-dir . --timeout 60 -- <wp args>",
         "Run WP-CLI on a deployed remote instance.", "wp wordpress cli"),
        ("./sb wp --remote <R> --stack <slug> --timeout 60 -- <wp args>",
         "Run WP-CLI inside a hosted stack in one call.", "wp wordpress cli stack hosted"),
        ("./sb doctor", "Diagnose one local instance and controller health.",
         "debug diagnose health"),
        ("./sb resources status --remote <R> --fast --json", "Show remote disk capacity and attribution.",
         "disk storage space resources"),
        ("./sb secrets inspect --source <alias> --mode keys --json",
         "List secret key names without values.", "secret secrets credential key"),
        ("./sb feedback submit --category bug --severity high --summary \"<finding>\" --details \"<evidence>\" --json",
         "Record a Sandbox defect or workaround.", "feedback bug report"),
    )),
    ("teardown", "Teardown", (
        ("./sb down", "Stop the local instance's containers.", "stop teardown"),
        ("./sb instance delete <name> --dry-run --json",
         "Preview what deleting one instance would remove; changes nothing.",
         "delete remove destroy instance preview dry run"),
        ("./sb instance delete <name>", "Permanently delete one instance.",
         "delete remove destroy instance"),
        ("./sb workspace release <name> --remote <R>",
         "Release a remote checkout, by its checkout name, so the next reap reclaims it.", "release workspace cleanup"),
        ("./sb host stack down --remote <R> --name <slug> --confirm",
         "Stop and remove one hosted stack.", "stop teardown stack hosted"),
        ("./sb job-cleanup <id> --remote <R> --logs --artifacts --metrics --json",
         "Delete a terminal job's retained evidence.", "job cleanup logs artifacts"),
    )),
)

_GUIDE_KIND_INTENT = {
    "exec": "exec-debug",
    "logs": "exec-debug",
    "jobs": "remote-jobs",
    "deploy": "remote-jobs",
}

# Query words that mean the same task.  A query word in a group matches every
# word in that group.
_GUIDE_SYNONYMS = (
    frozenset({"delete", "rm", "remove", "destroy", "teardown", "down", "release",
               "cleanup", "clean", "reap"}),
    frozenset({"list", "ls", "inventory"}),
    frozenset({"wait", "poll", "follow"}),
    frozenset({"job", "jobs"}),
    frozenset({"exec", "shell"}),
    frozenset({"stack", "stacks", "hosted"}),
    frozenset({"remote", "remotes", "vps"}),
    frozenset({"secret", "secrets", "credential", "credentials"}),
    frozenset({"snapshot", "snapshots", "restore", "backup"}),
    frozenset({"wp", "wordpress"}),
    frozenset({"feedback", "bug", "report"}),
    frozenset({"logs", "log", "tail"}),
)

# The registry is the source of truth for the public command inventory.  Keep
# this exclusion explicit even when it is empty: a future controller-only
# command must opt out here rather than silently disappearing from `sb guide`.
# These names are intentionally not inferred from module ownership or parser
# shape, because those are implementation details rather than public API.
GUIDE_INTERNAL_ONLY_COMMANDS = frozenset()
GUIDE_COMMAND_EXCLUSIONS = GUIDE_INTERNAL_ONLY_COMMANDS


def _guide_invocation() -> str:
    """Return a command users can actually run from this checkout.

    Release/source archives may contain the Python package without the tracked
    `sb` wrapper.  Prefer a local/installed `sb`, otherwise show the portable
    module invocation instead of emitting a dead `./sb ...` recipe.
    """
    argv0 = Path(sys.argv[0]).expanduser()
    if argv0.name == "sb" and argv0.exists():
        return "./sb"
    local = Path.cwd() / "sb"
    if local.is_file() and local.stat().st_mode & 0o111:
        return "./sb"
    installed = shutil.which("sb")
    if installed:
        return "sb"
    return f"{shlex.quote(sys.executable)} -m sandbox.cli"


def _with_invocation(command: str, invocation: str) -> str:
    """Replace the checked-in wrapper prefix in a curated guide command."""
    return command.replace("./sb", invocation)


def _public_command_catalog(invocation: str) -> list[dict[str, str]]:
    """Render every public command registered by the CLI manifest."""
    from sandbox.registry import COMMAND_SPECS

    catalog = []
    for spec in COMMAND_SPECS.specs():
        if spec.name in GUIDE_INTERNAL_ONLY_COMMANDS:
            continue
        doc = (getattr(spec.handler, "__doc__", "") or "").strip().splitlines()
        purpose = doc[0].strip() if doc else f"Run the {spec.name} command."
        catalog.append({
            "name": spec.name,
            "command": f"{invocation} {spec.name}",
            "purpose": purpose,
            "aliases": ", ".join(spec.aliases),
        })
    return catalog


def configure_exec_parser(parser) -> None:
    parser.description = "Run argv in the WordPress wp service or declared Compose public service."
    parser.add_argument("--project-dir", default=None,
                        help="project directory whose registered instance should run (default: current directory)")
    parser.add_argument("command", nargs="...", help="argv after --; shell text is not inferred")
    parser.add_argument("--json", action="store_true", help="emit the runtime result as JSON")
    target = parser.add_mutually_exclusive_group()
    target.add_argument("--local", action="store_true", help="use the host-local durable job runtime")
    target.add_argument("--remote", help="use a provisioned remote durable job runtime")
    parser.add_argument("--workspace", help="persistent or isolated workspace label")
    parser.add_argument("--timeout", type=int, help="finite maximum execution time in seconds")
    parser.add_argument("--execution-profile", dest="profile",
                        help="named execution policy profile")
    parser.add_argument("--stall-seconds", type=int)
    parser.add_argument("--cancel-grace-seconds", type=int)
    parser.add_argument("--cancel-on-stall", action="store_true", default=None)
    parser.add_argument("--no-cancel-on-stall", action="store_false", dest="cancel_on_stall")
    parser.add_argument("--cleanup-policy", choices=("retain", "always", "on-success", "ephemeral"))
    parser.add_argument("--detach", action="store_true", help="return a durable job ID without waiting")
    parser.add_argument("--request-id",
                        help="stable idempotency key for a durable submission")
    parser.add_argument("--output-profile", help="retained-output presentation profile")
    # Internal controller escape hatch.  A remote durable job has already
    # selected its VPS and owns the process/output lifecycle; it needs to
    # invoke the project Compose service directly without recursively creating
    # another durable job because that project's policy is remote-first.
    parser.add_argument("--in-instance", action="store_true", help=argparse.SUPPRESS)
    # Internal controller step: hand entries a root container wrote into the
    # workspace bind mount back to the Sandbox user. Fail-soft by contract.
    parser.add_argument("--repair-workspace-ownership", action="store_true",
                        help=argparse.SUPPRESS)
    # Contract probe a controller runs over SSH before staging a WordPress
    # exec job: prints the contract and exits 0 before any instance routing.
    parser.add_argument("--wordpress-exec-contract", action="store_true", help=argparse.SUPPRESS)


def _status_exit_code(value, *, timed_out: bool = False) -> int:
    """Map a child or job status to a CLI exit status.

    Deadline expiry is 124 whatever signal ended the child. A negative
    (signal) status becomes the shell's 128 + N; anything else unusable is 1.
    """
    if timed_out:
        return 124
    if isinstance(value, bool) or not isinstance(value, int):
        return 1
    if value < 0:
        return min(255, 128 - value)
    return value if 1 <= value <= 255 else 1


def _exec_exit_code(data: dict) -> int:
    """Return a safe child exit status from an operation envelope."""
    return _status_exit_code(data.get("exit_code"), timed_out=(
        (data.get("reason") or {}).get("code") == "exec_timed_out"))


def _job_exit_code(state: dict) -> int:
    """Return the CLI exit status for one terminal durable job."""
    return _status_exit_code(state.get("exit_code"),
                             timed_out=state.get("lifecycle") == "timed_out")


_REMOTE_EXEC_TERMINAL_STATES = frozenset({
    "succeeded", "failed", "timed_out", "cancelled", "interrupted",
})
_REMOTE_EXEC_ACTIVE_STATES = frozenset({"accepted", "queued", "running", "cancelling"})
_REMOTE_EXEC_OUTPUT_PAGE_BYTES = 65_536
# One trip: the remote home lookup (15) and the command (5).
_REMOTE_EXEC_STATUS_TIMEOUT_SECONDS = 20
_REMOTE_EXEC_OUTPUT_TIMEOUT_SECONDS = 25
_REMOTE_EXEC_OBSERVATION_GRACE_SECONDS = 5


def _remote_exec_failure(remote_name: str, message: str, *, job_id: str | None = None,
                         accepted: bool = False, as_json: bool = False,
                         resume: str | None = None) -> None:
    """Report a bounded follow failure without converting acceptance into success.

    With ``resume`` the job may still be fine: name that command and exit 75.
    """
    if as_json:
        payload = {
            "ok": False,
            "status": "unknown",
            "acceptance": "accepted" if accepted else "unknown",
            "operation": "exec",
            "target": {"kind": "remote", "remote": remote_name},
            "error": message[:500],
        }
        if job_id:
            payload["job_id"] = job_id
            payload["recovery"] = shlex.join([
                "./sb", "job-status", job_id, "--remote", remote_name, "--json",
            ])
        if resume:
            payload["resume_cmd"] = resume
        print(json.dumps(payload, sort_keys=True))
    else:
        if job_id:
            command = shlex.join(["./sb", "job-status", job_id, "--remote", remote_name, "--json"])
            recovery = f" Accepted job {job_id}; inspect it with `{command}`."
        else:
            recovery = ""
        if resume:
            recovery += f" Keep waiting with `{resume}`; do not submit it again."
        print(f"error: {message}.{recovery}", file=sys.stderr)
    from sandbox.application.job_wait import PENDING_EXIT_CODE
    raise SystemExit(PENDING_EXIT_CODE if resume else 1)


def _validate_remote_exec_acceptance(accepted: object, remote_name: str,
                                     *, as_json: bool) -> str:
    """Require the durable receipt before any remote follow can claim success."""
    from sandbox.jobs.models import validate_ack_job_id

    if not isinstance(accepted, dict) or accepted.get("ok") is not True or \
            accepted.get("status") != "accepted":
        _remote_exec_failure(remote_name,
                             "remote exec acceptance is unknown or malformed",
                             as_json=as_json)
    try:
        job_id = validate_ack_job_id(accepted.get("job_id"))
    except ValueError:
        _remote_exec_failure(remote_name,
                             "remote exec acceptance is unknown or malformed",
                             as_json=as_json)
    return job_id


def _validate_remote_exec_status(state: object, job_id: str) -> tuple[str, dict]:
    """Accept only the selected job's successful status envelope and known lifecycle."""
    if not isinstance(state, dict) or state.get("ok") is not True or \
            state.get("job_id") != job_id:
        raise ValueError("remote job status is unknown or malformed")
    lifecycle = state.get("lifecycle")
    if not isinstance(lifecycle, str) or lifecycle not in (
            _REMOTE_EXEC_ACTIVE_STATES | _REMOTE_EXEC_TERMINAL_STATES):
        raise ValueError("remote job status is unknown or malformed")
    if lifecycle == "succeeded":
        exit_code = state.get("exit_code")
        if isinstance(exit_code, bool) or not isinstance(exit_code, int) or exit_code != 0:
            raise ValueError("remote job success status is missing exit_code=0")
    return lifecycle, state


def _validate_remote_exec_output(page: object, job_id: str) -> dict:
    """Validate one bounded retained-output page before rendering or advancing its cursor."""
    cursor = page.get("cursor") if isinstance(page, dict) else None
    if not isinstance(page, dict) or page.get("ok") is not True or \
            page.get("job_id") != job_id or not isinstance(page.get("data"), str) or \
            not isinstance(cursor, str) or len(cursor) > 4096 or \
            re.fullmatch(r"[A-Za-z0-9_-]+={0,2}", cursor) is None or \
            type(page.get("has_more")) is not bool:
        raise ValueError("remote job output page is unknown or malformed")
    if len(page["data"].encode("utf-8", errors="replace")) > _REMOTE_EXEC_OUTPUT_PAGE_BYTES:
        raise ValueError("remote job output page exceeded its requested bound")
    return page


def _job_ok(state: dict) -> bool:
    """One success rule for an exec job, local or remote: it succeeded with exit code 0."""
    code = state.get("exit_code")
    return (state.get("lifecycle") == "succeeded"
            and isinstance(code, int) and not isinstance(code, bool) and code == 0)


def _follow_remote_exec(transport, remote_name: str, accepted: dict, job_id: str,
                        policy, output_profile: str, *, as_json: bool) -> None:
    """Wait for one remote exec within its resolved deadline and read bounded output pages."""
    from sandbox.transports.remote_jobs import RemoteJobTransportError

    from sandbox.application.job_wait import MAX_READ_INTERVAL, resume_command, status_unread

    started = time.monotonic()
    wait_deadline = started + policy.deadline_seconds + _REMOTE_EXEC_OBSERVATION_GRACE_SECONDS
    attached_human = bool(sys.stdout.isatty() and not as_json)
    cursor = None
    page = None
    terminal_state = None
    # A failed status read means "not known yet": wait on, to the same limit.
    unread = 0

    while terminal_state is None:
        remaining = wait_deadline - time.monotonic()
        if remaining < 1:
            if unread:
                _remote_exec_failure(
                    remote_name, "remote job status could not be read before the wait limit",
                    job_id=job_id, accepted=True, as_json=as_json,
                    resume=resume_command(job_id, remote_name))
            _remote_exec_failure(
                remote_name,
                "remote exec did not reach a terminal status within its resolved deadline",
                job_id=job_id, accepted=True, as_json=as_json,
            )
        try:
            state = transport.status(
                remote_name, job_id,
                timeout=min(_REMOTE_EXEC_STATUS_TIMEOUT_SECONDS, int(remaining)),
                budget_seconds=remaining,  # Shared by every step of this read.
            )
        except Exception:  # noqa: BLE001 - the job is accepted; only this read failed
            state = None
        if status_unread(state):
            unread += 1
            pause = min(MAX_READ_INTERVAL, 2.0 ** min(unread, 5))
            time.sleep(min(pause, max(0.0, wait_deadline - time.monotonic())))
            continue
        unread = 0
        try:
            lifecycle, state = _validate_remote_exec_status(state, job_id)
        except ValueError as exc:
            _remote_exec_failure(remote_name, str(exc), job_id=job_id,
                                 accepted=True, as_json=as_json)
        if lifecycle in _REMOTE_EXEC_TERMINAL_STATES:
            terminal_state = state
            break

        # Each transport request has its own finite timeout. Leave enough room
        # for the 25-second bounded output read before the resolved wait deadline.
        remaining = wait_deadline - time.monotonic()
        if attached_human and remaining > _REMOTE_EXEC_OUTPUT_TIMEOUT_SECONDS:
            try:
                page = _validate_remote_exec_output(transport.read_output(
                    remote_name, job_id, cursor=cursor,
                    max_bytes=_REMOTE_EXEC_OUTPUT_PAGE_BYTES,
                    wait_seconds=2, profile=output_profile,
                ), job_id)
            except RemoteJobTransportError:
                # The next page starts at the same cursor, so nothing is skipped.
                time.sleep(min(2.0, max(0.0, wait_deadline - time.monotonic())))
                continue
            except Exception:
                _remote_exec_failure(remote_name, "remote job output observation failed",
                                     job_id=job_id, accepted=True, as_json=as_json)
            if page["data"]:
                print(page["data"], end="", flush=True)
            cursor = page["cursor"]
        else:
            time.sleep(min(2.0, max(0.0, remaining)))

    # JSON and non-terminal callers get one bounded final page. Attached human
    # callers resume from the last acknowledged cursor and print that page too.
    try:
        page = _validate_remote_exec_output(transport.read_output(
            remote_name, job_id, cursor=cursor,
            max_bytes=_REMOTE_EXEC_OUTPUT_PAGE_BYTES,
            wait_seconds=0, profile=output_profile,
        ), job_id)
    except RemoteJobTransportError as exc:
        _remote_exec_failure(remote_name, str(exc), job_id=job_id,
                             accepted=True, as_json=as_json)
    except Exception:
        _remote_exec_failure(remote_name, "remote job output observation failed",
                             job_id=job_id, accepted=True, as_json=as_json)

    if as_json:
        payload = {**accepted, "ok": _job_ok(terminal_state),
                   "result": terminal_state, "output": page}
        print(json.dumps(payload, sort_keys=True))
    elif not attached_human and page["data"]:
        print(page["data"], end="")
    elif attached_human and page["data"]:
        print(page["data"], end="", flush=True)
    if page["has_more"]:
        command = shlex.join([
            "./sb", "job-output", job_id, "--remote", remote_name,
            "--cursor", page["cursor"],
        ])
        print(
            f"remote exec output continues; resume with `{command}`.",
            file=sys.stderr,
        )

    if terminal_state["lifecycle"] != "succeeded":
        code = _job_exit_code(terminal_state)
        if not as_json:
            print(
                f"remote exec job {job_id} {terminal_state['lifecycle']} "
                f"(exit={terminal_state.get('exit_code')})",
                file=sys.stderr,
            )
        raise SystemExit(code)


def _emit_exec_result(data: dict, *, as_json: bool) -> None:
    """Render one Compose exec result while preserving its child streams.

    Human output keeps stdout and stderr separate so a durable parent can
    retain the same evidence. JSON callers receive one machine-readable
    envelope; the streams remain fields in that envelope to preserve the
    contract that stdout contains one document.
    """
    if as_json:
        print(json.dumps(data))
    else:
        stdout = data.get("stdout", data.get("output", ""))
        stderr = data.get("stderr", "")
        if isinstance(stdout, str):
            print(stdout, end="")
        if isinstance(stderr, str):
            print(stderr, file=sys.stderr, end="")
    if not data.get("ok", True):
        raise SystemExit(_exec_exit_code(data))


def configure_guide_parser(parser) -> None:
    parser.description = "Show the CLI-first workflow for a project runtime."
    parser.add_argument("--project-dir", default=None,
                        help="project to inspect (default: current directory when configured)")
    parser.add_argument("--local", action="store_true",
                        help="explicitly select the host-local guide context")
    parser.add_argument("--json", action="store_true", help="emit a machine-readable command catalog")
    parser.add_argument("--search", metavar="KEYWORD",
                        help="print only the recipes matching KEYWORD (e.g. delete, stack, exec, wait)")


def _require_matching_remote_instance(args, target) -> None:
    """Refuse an explicit --instance that names another project's workspace.

    Remote exec deploys the caller's working tree first, so it runs in the
    instance derived from the resolved project and workspace label. An
    explicit --instance used to be ignored, sending the command into whatever
    project the cwd belonged to. An explicit selector must match or fail.
    """
    requested = getattr(args, "instance", None)
    if not requested:
        return
    from sandbox.core import _remote
    try:
        expected = _remote.remote_workspace_instance_name(
            target.project_root, target.workspace_label)
    except ValueError as exc:
        die(f"remote_instance_mismatch: {exc}")
    if requested == expected:
        return
    message = (
        f"--instance {requested} is not the remote instance for project "
        f"{target.project_root} (workspace '{target.workspace_label}' runs in "
        f"{expected}). Remote exec deploys the project's working tree, so select "
        "the project, not just the instance: pass --project-dir <that project> "
        "and, for a non-default workspace, --workspace <label>.")
    if getattr(args, "json", False):
        print(json.dumps({"ok": False, "code": "remote_instance_mismatch",
                          "error": message, "requested_instance": requested,
                          "resolved_instance": expected,
                          "project_root": str(target.project_root),
                          "workspace": target.workspace_label}))
        raise SystemExit(2)
    die(f"remote_instance_mismatch: {message}", 2)


def _same_root(left, right) -> bool:
    return Path(str(left)).expanduser().resolve() == Path(str(right)).expanduser().resolve()


def _exec_selectors(args) -> tuple[str | None, str | None]:
    """Return the effective (instance, label) selectors, CLI first, then env.

    Every exec path validates against this one pair, so a selector cannot be
    honoured on one entry point and silently dropped on another.
    """
    import os
    return (getattr(args, "instance", None) or os.environ.get("SANDBOX_INSTANCE") or None,
            getattr(args, "label", None) or os.environ.get("SANDBOX_LABEL") or None)


class ExecRefused(ValueError):
    """An exec selector or target refusal, raised where a caller must not exit."""


def _selected_owner_problem(owner: dict, name: str, label: str | None,
                            project_root: str | None) -> str | None:
    """Why the project root or label does not also name this record, or None."""
    if project_root and owner.get("root") and not _same_root(owner["root"], project_root):
        return (f"exec_selector_conflict: instance '{name}' belongs to project "
                f"{owner['root']}, not {project_root}; pass --project-dir {owner['root']} "
                "or omit --instance.")
    owner_label = owner.get("label", "default")
    if label and label != owner_label:
        return (f"exec_selector_conflict: instance '{name}' has label '{owner_label}', "
                f"not '{label}'; omit --label (or SANDBOX_LABEL) or select the matching instance.")
    return None


def _require_selected_owner(owner: dict, name: str, label: str | None,
                            project_root: str | None) -> None:
    """Refuse a record that the project root or label does not also name."""
    problem = _selected_owner_problem(owner, name, label, project_root)
    if problem is not None:
        die(problem, 2)


def _resolve_local_exec_owner(args, project_root: str) -> dict:
    """Return the one registry record a local exec runs in, or raise ExecRefused.

    The project root and the effective --instance/--label (or their
    SANDBOX_* variables) must name the same record. A selector for another
    project is refused rather than mixed with this project's root, because the
    instance path looks the record up again by root and label and could land
    in a different instance.
    """
    sc = _core()
    requested, label = _exec_selectors(args)
    if requested:
        owner = sc.registry_find_instance(requested)
        if not owner or not owner.get("root"):
            raise ExecRefused(f"unknown instance '{requested}'")
    else:
        try:
            # The resolver lives in sandbox.core, not in the legacy sandbox_core module.
            owner = resolve_registered_instance(project_root, label=label)
        except Exception as exc:
            raise ExecRefused(str(exc)) from None
        if not owner or not owner.get("instance"):
            raise ExecRefused(
                f"no sandbox instance for project directory {project_root}"
                + (f" with label '{label}'" if label else "")
                + "; run `sb ensure --project-dir DIR` to create one; to run a host "
                "command without an instance, use `sb job-start --local --project-dir DIR -- <argv>`.")
        requested = owner["instance"]
    problem = _selected_owner_problem(owner, requested, label, project_root)
    if problem is not None:
        raise ExecRefused(problem)
    return {**owner, "instance": requested, "label": owner.get("label", "default")}


def _local_exec_owner(args, project_root: str) -> dict:
    """``_resolve_local_exec_owner`` for the CLI: a refusal exits 2."""
    try:
        return _resolve_local_exec_owner(args, project_root)
    except ExecRefused as exc:
        die(str(exc), 2)


def _in_instance_payload(owner: dict, command, deadline_seconds: int) -> tuple:
    """The durable job argv that re-enters exec in the one resolved instance."""
    return (str(Path(__file__).resolve().parents[2] / "sb"), "exec",
            "--local", "--in-instance", "--project-dir", str(owner["root"]),
            "--instance", owner["instance"], "--label", owner["label"],
            "--timeout", str(deadline_seconds), "--", *command)


def wordpress_exec_job(target, command, deadline_seconds: int, *,
                       instance: str | None = None, label: str | None = None):
    """``(kind, argv, workspace label)`` for MCP ``instance_exec``, or a refusal payload.

    The same admission as ``sb exec``: a WordPress project gets a
    ``wordpress-exec`` job (capability probe first on a remote, the resolved
    instance locally; admission then takes that instance's lock on the
    execution host); anything else keeps ``runtime-exec``.
    """
    from types import SimpleNamespace
    if not _wordpress_exec_selected(target.project_root):
        return "runtime-exec", tuple(command), target.workspace_label
    if target.kind == "remote":
        from sandbox.transports.remote_jobs import RemoteJobTransportError
        try:
            refusal = _remote_wordpress_exec_refusal(target.remote_name)
        except RemoteJobTransportError as exc:
            return exc.to_payload(remote=target.remote_name, operation="exec")
        if refusal is not None:
            return {"ok": False, "code": "remote_wordpress_exec_unavailable", "error": refusal}
        return "wordpress-exec", tuple(command), target.workspace_label
    try:
        owner = _resolve_local_exec_owner(SimpleNamespace(instance=instance, label=label),
                                          target.project_root)
    except ExecRefused as exc:
        return {"ok": False, "code": "exec_selector_conflict", "error": str(exc)}
    return ("wordpress-exec", _in_instance_payload(owner, command, deadline_seconds),
            target.workspace_label)


def _remote_descriptor_refusal(project_root: str) -> str | None:
    """Explain why the staged remote workspace would lack this descriptor.

    Remote jobs push the checkout's HEAD plus the dirty overlay the deployer
    builds, and run ``sb ensure`` at the checkout root. So the descriptor must
    be carried by exactly that: it is in the overlay (the deployer's own
    validation, which accepts regular files only), or HEAD's tree has it as a
    file, or as a committed relative symlink whose target the same rule
    carries. Anything Git cannot answer is a refusal.
    """
    import os
    import subprocess
    from sandbox.config.descriptors import primary_config
    from sandbox.core._remote import (capture_uncommitted, dirty_overlay_entries, git_environment,
                                      overlay_member)

    root = Path(project_root).expanduser().resolve()
    descriptor = primary_config(root)
    if descriptor is None:
        return None
    remedy = ("keep a committed sandbox.config.json in the checkout root (or its "
              ".config/sandbox), or use sb job-start for a host command")

    def git(*argv):
        return subprocess.run(["git", *argv], cwd=str(root), env=git_environment(),
                              capture_output=True, check=False, timeout=30)

    toplevel = git("rev-parse", "--show-toplevel")
    if toplevel.returncode != 0 or git("rev-parse", "--verify", "-q", "HEAD^{commit}").returncode != 0:
        return f"{root} is not a Git checkout with a commit, so remote exec cannot stage it; {remedy}"
    checkout = Path(os.fsdecode(toplevel.stdout).strip()).resolve()
    if checkout != root:
        return (f"the project root {root} is inside the Git checkout {checkout}; remote exec "
                f"stages the whole checkout and runs at its root, where this descriptor is absent; {remedy}")
    try:
        overlay, deleted = dirty_overlay_entries(root, *capture_uncommitted(root))
    except (OSError, RuntimeError, ValueError) as exc:
        return f"the deployer would refuse this working tree ({exc}); {remedy}"

    def carried(relative: str, depth: int = 0) -> str | None:
        if relative in overlay:
            try:
                member = overlay_member(root, relative)
            except ValueError as exc:
                return f"{relative} is a working-tree change the deployer refuses ({exc})"
            return None if member is not None else f"{relative} is missing from the working tree"
        if relative in deleted:
            return f"{relative} is deleted in the working tree"
        listed = git("ls-tree", "-z", "HEAD", "--", relative)
        entry = listed.stdout.split(b"\0", 1)[0]
        meta, _, path = entry.partition(b"\t")
        fields = meta.split()
        if listed.returncode != 0 or len(fields) != 3 or os.fsdecode(path) != relative:
            return f"{relative} is not committed or in the deployable working-tree changes"
        mode, kind, blob = (os.fsdecode(value) for value in fields)
        if kind == "blob" and mode in {"100644", "100755"}:
            return None
        if kind == "blob" and mode == "120000":
            target = os.fsdecode(git("cat-file", "blob", blob).stdout)
            # `..` is refused outright: normalising it away would hide a
            # component (an ignored or missing directory) the staged tree
            # lacks, where the link would not resolve.
            if os.path.isabs(target) or ".." in target.split("/") or depth >= 8:
                return f"the committed symlink {relative} does not resolve inside the checkout"
            resolved = os.path.normpath(os.path.join(os.path.dirname(relative), target))
            problem = carried(resolved, depth + 1)
            return None if problem is None else f"the committed symlink {relative} -> {target}: {problem}"
        return f"{relative} is a {'submodule' if kind == 'commit' else kind}, not a committed file"

    try:
        relative = Path(os.path.abspath(descriptor)).relative_to(root).as_posix()
    except ValueError:
        problem = f"{descriptor} is outside the checkout (shared config home)"
    else:
        problem = carried(relative)
    if problem is None:
        return None
    return f"the project descriptor is not carried to the remote: {problem}; {remedy}"


_EXEC_DEADLINE_ENV = "SANDBOX_DURABLE_DEADLINE_AT"
_EXEC_RECEIPT_ENV = "SANDBOX_DURABLE_EXEC_RECEIPT"
# Taken from the job's deadline before the command gets any of it: removing
# the one-off container must fit after the command stops.
_EXEC_CLEANUP_RESERVE_SECONDS = 20
WORDPRESS_EXEC_CONTRACT = "job.wordpress-exec.v1"


def _durable_exec_budget(requested: int | None) -> tuple[int | None, bool]:
    """Fit the instance exec inside its durable job's deadline.

    Returns ``(timeout, exhausted)``. The supervisor exports the deadline only
    for WordPress exec jobs; the command then gets what is left after the
    cleanup reserve, so it is stopped and its container removed before the
    supervisor's own deadline. Without the variable the requested timeout
    stands.
    """
    import os
    try:
        remaining = float(os.environ[_EXEC_DEADLINE_ENV]) - time.time()
    except (KeyError, ValueError):
        return requested, False
    budget = int(remaining - _EXEC_CLEANUP_RESERVE_SECONDS)
    if budget < 1:
        return requested, True
    return (budget if requested is None else min(requested, budget)), False


def _runtime_bound_job_service(service, project_root: str):
    """Decide host versus managed-native once, and pin the job service to it.

    The submitted argv depends on that decision (the host wrapper or the
    user's argv for the guest), and the job service otherwise re-reads the
    project config when it writes the descriptor. The pinned selector
    re-reads it too and refuses a change, so the descriptor never pairs one
    runtime with the other runtime's argv. Returns ``(service, managed)``.
    """
    import dataclasses
    from sandbox.application.context import managed_native_project_selected
    fresh = getattr(service, "runtime_selector", None) or managed_native_project_selected
    managed = bool(fresh(project_root, label="default"))
    if not dataclasses.is_dataclass(service) or not hasattr(service, "runtime_selector"):
        return service, managed

    def selector(root, *, label="default"):
        if bool(fresh(root, label=label)) != managed:
            raise RuntimeError(_RUNTIME_CHANGED)
        return managed

    return dataclasses.replace(service, runtime_selector=selector), managed


_RUNTIME_CHANGED = ("execution_runtime_changed: the project's runtime changed between exec "
                    "admission and launch; nothing was started, submit again")
_LOCAL_STREAM_LIMIT = 1_048_576


def _read_local_stream(service, job_id: str, stream: str) -> tuple[str, str | None]:
    """Read one retained local job stream, at most 1 MiB.

    Returns ``(text, cursor)``; ``cursor`` is where to resume when more is
    retained than this attached read shows.
    """
    from sandbox.jobs.models import OutputQuery
    chunks, cursor, size = [], None, 0
    while True:
        page = service.read_output(job_id, OutputQuery(stream=stream, cursor=cursor))
        data = page.get("data") or ""
        chunks.append(data)
        size += len(data.encode("utf-8", errors="replace"))
        if not page.get("has_more") or not page.get("cursor") or page.get("cursor") == cursor:
            return "".join(chunks), None
        cursor = page["cursor"]
        if size >= _LOCAL_STREAM_LIMIT:
            return "".join(chunks), cursor


def _wordpress_exec_selected(project_root: str) -> bool:
    """True when exec runs argv in a one-off container of the wp service."""
    from sandbox.config.descriptors import discover_project_kind, primary_config
    from sandbox.application.context import managed_native_project_selected
    return (primary_config(project_root) is not None
            and discover_project_kind(project_root) == "wordpress"
            and not managed_native_project_selected(project_root))


def _remote_wordpress_exec_refusal(remote_name: str, transport=None) -> str | None:
    """Refuse before staging when the remote's installed sb lacks WordPress exec.

    The remote supervisor must label the container for the job and scope the
    deadline and receipt to it, which only a runtime that answers this probe does.
    The probe runs through the job transport, so an SSH failure or a timeout
    raises RemoteJobTransportError as itself instead of reading as outdated.
    """
    if transport is None:
        from sandbox.core import _remote
        from sandbox.transports.remote_jobs import RemoteJobTransport
        transport = RemoteJobTransport(deploy=_remote.deploy_exact_working_tree,
            ssh_run=_remote.ssh_run, remote_lookup=_remote.get_remote,
            remote_sb_path=_remote.remote_sb_path)
    if transport.probe_contract(remote_name, ["exec", "--wordpress-exec-contract"],
                                WORDPRESS_EXEC_CONTRACT):
        return None
    return (f"remote {remote_name} runs an installed sb without WordPress exec "
            f"({WORDPRESS_EXEC_CONTRACT}); migrate the remote (sb remote service migrate "
            f"{remote_name} --confirm), then run exec again")


def _exec_preconfiguration(args) -> bool:
    """Answer the WordPress exec contract probe before any instance routing."""
    if not getattr(args, "wordpress_exec_contract", False):
        return False
    print(WORDPRESS_EXEC_CONTRACT)
    return True


def _repair_workspace_ownership(cfg, args, project_dir: str) -> None:
    """Run the bounded, fail-soft ownership repair for one Compose workspace.

    Prints one summary line on stderr (or one JSON document with --json) and
    exits 0 when ownership is repaired or there is nothing to repair, 1 when
    the repair could not run. Callers chain it with ``|| true``; it never
    replaces the exit status of the command it follows.
    """
    try:
        root = str(_core().find_project_root(Path(project_dir)))
        # A fixed find/chown maintenance operation, not a project payload: it
        # carries no caller argv, so the execution gateway does not apply.
        service = runtime_service(cfg)
        result = service.invoke(OperationRequest(
            project_root=root, operation="ownership_repair",
            label=getattr(args, "label", None) or "default",
            arguments={"timeout": min(int(getattr(args, "timeout", None) or 300), 600)},
        ))
    except Exception as exc:  # fail-soft: the repair must never crash a job
        result = OperationError("ownership_repair_failed",
                                f"{type(exc).__name__}: {str(exc)[:300]}")
    if isinstance(result, OperationError):
        # A runtime without the capability (WordPress, Herd) has nothing to
        # repair this way; that is a skip, not a failure line on every job.
        skipped = result.code in {"unsupported_capability", "unsupported_kind"}
        data = {"ok": skipped, "repaired": False,
                "reason": {"code": result.code, "message": result.message}}
    else:
        data = {"ok": bool(result.ok), **dict(result.data)}
    if getattr(args, "json", False):
        print(json.dumps(data))
    else:
        reason = (data.get("reason") or {}).get("code")
        state = ("repaired" if data.get("repaired") else
                 "skipped" if data.get("ok") else "failed")
        print(f"[sandbox] workspace ownership repair: {state}"
              + (f" ({reason})" if reason else ""), file=sys.stderr)
    if not data.get("ok"):
        raise SystemExit(1)


def cmd_exec(cfg, args) -> None:
    """Execute explicit argv in a declared project instance without MCP."""
    project_dir = getattr(args, "project_dir", None) or str(Path.cwd())
    if getattr(args, "repair_workspace_ownership", False):
        _repair_workspace_ownership(cfg, args, project_dir)
        return
    command = list(getattr(args, "command", ()) or ())
    # argparse REMAINDER deliberately retains the conventional separator. It
    # is syntax, not part of the command passed to the container.
    if command[:1] == ["--"]:
        command = command[1:]
    if not command:
        die("usage: ./sb exec -- <argv...>")
    if any(not isinstance(item, str) or not item or "\x00" in item for item in command):
        die("exec requires a non-empty argv list without NUL bytes")

    request_id = getattr(args, "request_id", None)
    if request_id and getattr(args, "in_instance", False):
        die("--request-id requires durable execution; add --detach or select --local/--remote")

    target = None
    if not args.local and not args.remote:
        # Resolve the configured target even when the caller did not spell out
        # a durable-job flag.  A project that opts into a remote default must
        # not silently fall back to direct local Compose execution.
        from sandbox.application.context import durable_job_dependencies
        from sandbox.application.target_service import TargetResolutionError
        from sandbox.jobs.models import TargetRequest
        try:
            target = durable_job_dependencies()["target_service"].resolve(TargetRequest(
                project_dir=project_dir, workspace=args.workspace,
                required_capability="job.exec",
            ))
        except TargetResolutionError as exc:
            from sandbox.readiness.errors import raise_registration_refusal
            raise_registration_refusal(exc)
            die(f"{exc.code}: {exc}")

    # The remote transport's in-instance controller has already selected its
    # VPS and ensured the project Compose service. It must invoke that service
    # directly; submitting another local durable job would execute the argv on
    # the VPS host instead of in the declared container image.
    # WordPress exec always runs as a durable wordpress-exec job (the adapter
    # refuses any other entry point), so bare `sb exec` takes the attached
    # durable path for a WordPress project.
    try:
        wordpress_direct = (not args.in_instance and not args.local and not args.remote
                            and not args.detach and target is not None and target.kind == "local"
                            and _wordpress_exec_selected(target.project_root))
    except (OSError, ValueError):
        wordpress_direct = False
    if (request_id and not args.in_instance and not args.local and not args.remote and
            not args.detach and target is not None and target.kind == "local"
            and not wordpress_direct):
        die("--request-id requires durable execution; add --detach or select --local/--remote")

    if not args.in_instance and (args.local or args.remote or args.detach or wordpress_direct or
                                 (target is not None and target.kind == "remote")):
        from sandbox.application.context import durable_job_dependencies
        from sandbox.application.target_service import TargetResolutionError
        from sandbox.jobs.models import JobSubmission, TargetRequest
        from sandbox.commands.jobs_runtime import (_resolved_execution_policy, _resolved_output_profile,
                                                   _resolved_project_identity, _source_identity)
        if target is None:
            try:
                target = durable_job_dependencies()["target_service"].resolve(TargetRequest(
                    project_dir=project_dir, local=args.local, remote=args.remote,
                    workspace=args.workspace,
                    required_capability="job.exec" if args.remote else None,
                ))
            except TargetResolutionError as exc:
                from sandbox.readiness.errors import raise_registration_refusal
                raise_registration_refusal(exc)
                die(f"{exc.code}: {exc}")
        if target.kind == "remote":
            _require_matching_remote_instance(args, target)
        from sandbox.config.descriptors import primary_config
        try:
            declared = primary_config(target.project_root) is not None
            refusal = (_remote_descriptor_refusal(target.project_root)
                       if declared and target.kind == "remote" else None)
        except (OSError, ValueError, __import__("subprocess").SubprocessError) as exc:
            die(f"exec could not read the project descriptor: {exc}")
        if not declared:
            die("exec requires a declared Sandbox project (sandbox.config.json/yml/yaml); "
                "use sb job-start --project-dir DIR -- <argv> for a host command")
        if refusal is not None:
            die(f"exec_descriptor_not_transferred: {refusal}")
        policy = _resolved_execution_policy(target, args)
        output_profile = _resolved_output_profile(target, args.output_profile)
        source = _source_identity(target.project_root)
        payload = tuple(command)
        local_service = None
        workspace_label = target.workspace_label
        if target.kind == "remote":
            wordpress = _wordpress_exec_selected(target.project_root)
            if wordpress:
                from sandbox.transports.remote_jobs import RemoteJobTransportError
                try:
                    refusal = _remote_wordpress_exec_refusal(target.remote_name)
                except RemoteJobTransportError as exc:
                    die(f"remote_transport_failed: could not ask remote {target.remote_name} "
                        f"for WordPress exec support: {exc}")
                if refusal is not None:
                    die(f"remote_wordpress_exec_unavailable: {refusal}")
        else:
            local_service, managed = _runtime_bound_job_service(
                durable_job_dependencies()["job_service"], target.project_root)
            from sandbox.config.descriptors import discover_project_kind
            wordpress = not managed and discover_project_kind(target.project_root) == "wordpress"
            if managed:
                # The managed supervisor hands argv to the isolated guest as
                # is; a host `sb` path does not exist there. It always runs
                # the project's default instance.
                if any(_exec_selectors(args)):
                    owner = _local_exec_owner(args, target.project_root)
                    if owner["label"] != "default":
                        die("exec_selector_conflict: managed-native durable exec runs the "
                            "project's default instance; omit --instance/--label", 2)
            else:
                # The durable supervisor runs on the host. Re-enter the
                # instance path so user argv runs in the selected container,
                # naming the one record resolved here.
                owner = _local_exec_owner(args, target.project_root)
                payload = _in_instance_payload(owner, command, policy.deadline_seconds)
        # A WordPress exec job is its own kind: only its supervisor exports the
        # deadline, the outcome receipt and the registry ID its container is
        # labelled with, and sweeps exec containers when the job starts and ends.
        kind = ("wordpress-exec" if wordpress else
                "runtime-exec" if target.kind == "remote" else "exec")
        submission = JobSubmission(kind, target.project_root,
            _resolved_project_identity(target), target.kind,
            workspace_label, payload, policy.deadline_seconds, source,
            remote_name=target.remote_name, output_profile=output_profile,
            output_profile_definition=(getattr(target, "runtime_policy", {}).get("outputProfiles", {})
                                       .get(output_profile)),
            execution_profile=policy.execution_profile, deadline_source=policy.deadline_source,
            deadline_reminder=policy.deadline_reminder, stall_seconds=policy.stall_seconds,
            cancel_grace_seconds=policy.cancel_grace_seconds, cancel_on_stall=policy.cancel_on_stall,
            cleanup_policy=policy.cleanup_policy, execution_policy_provenance=policy.provenance,
            request_id=request_id)
        if target.kind == "remote":
            from sandbox.core import _remote
            from sandbox.transports.remote_jobs import RemoteJobTransport
            from sandbox.readiness.gate import require_ready
            transport = RemoteJobTransport(deploy=_remote.deploy_exact_working_tree,
                ssh_run=_remote.ssh_run, remote_lookup=_remote.get_remote,
                remote_sb_path=_remote.remote_sb_path, readiness=require_ready)
            accepted = transport.submit(submission)
        else:
            try:
                accepted = local_service.submit(submission)
            except RuntimeError as exc:
                if str(exc.__cause__ or exc) == _RUNTIME_CHANGED:
                    die(_RUNTIME_CHANGED)
                raise
        if target.kind == "remote":
            job_id = _validate_remote_exec_acceptance(
                accepted, target.remote_name, as_json=bool(args.json))
            if not args.detach:
                _follow_remote_exec(
                    transport, target.remote_name, accepted, job_id, policy,
                    output_profile, as_json=bool(args.json),
                )
                # Reached only on success: a failed exec exits in the follower.
                from sandbox.readiness import check as _readiness
                try:
                    _readiness.record_exec(target.remote_name, (getattr(target, "sources", None) or {}).get(
                        "identity") or target.project_root,
                        proof=getattr(transport, "readiness_proof", None))
                except (OSError, ValueError):
                    pass
                return
        if args.detach:
            from sandbox.application.job_wait import print_wait_command, with_wait_command
            wait_remote = target.remote_name if target.kind == "remote" else None
            if args.json:
                print(json.dumps(with_wait_command(accepted, wait_remote)))
            else:
                target_info = accepted.get("target", {})
                target_name = target_info.get("remote") or target_info.get("kind") or target.remote_name or target.kind
                deadline = accepted.get("deadline", {})
                print(f"{accepted['job_id']} target={target_name} "
                      f"workspace={accepted.get('workspace', target.workspace_label)} "
                      f"deadline={deadline.get('seconds', policy.deadline_seconds)}s "
                      f"source={deadline.get('source', submission.deadline_source)}")
                print_wait_command(accepted, wait_remote)
            return
        service = durable_job_dependencies()["job_service"]
        while True:
            state = service.get(accepted["job_id"])
            if state["lifecycle"] in {"succeeded", "failed", "timed_out", "cancelled", "interrupted"}:
                # Read each retained stream on its own so the caller gets
                # stdout and stderr where the child wrote them, and the
                # child's own exit status rather than a generic failure.
                read = {name: _read_local_stream(service, accepted["job_id"], name)
                        for name in ("stdout", "stderr")}
                streams = {name: text for name, (text, _cursor) in read.items()}
                if args.json:
                    # Keep the combined page (data, cursor, has_more) and add
                    # each stream beside it.
                    output = {**service.read_output(accepted["job_id"]), **streams}
                    # As the remote follower: success is the job's final
                    # state and exit code, not the acceptance.
                    print(json.dumps({**accepted, "ok": _job_ok(state), "result": state,
                                      "output": output}))
                else:
                    print(streams["stdout"], end="")
                    print(streams["stderr"], end="", file=sys.stderr)
                    for name, (_text, cursor) in read.items():
                        if cursor:
                            print(f"{name} continues; resume with `sb job-output "
                                  f"{accepted['job_id']} --stream {name} --cursor {cursor}`",
                                  file=sys.stderr)
                # The shell exit follows the same rule as the JSON ``ok``.
                if not _job_ok(state):
                    if not args.json:
                        print(f"job {accepted['job_id']} {state['lifecycle']} "
                              f"(exit={state.get('exit_code')})", file=sys.stderr)
                    raise SystemExit(_job_exit_code(state))
                return
            time.sleep(.1)

    project_root = config_file = None
    if args.in_instance:
        import os
        from sandbox.application.context import durable_job_dependencies
        from sandbox.application.target_service import TargetResolutionError
        from sandbox.jobs.models import TargetRequest
        from sandbox.transports.remote_jobs import EXEC_CONFIG_FILE_ENV
        config_file = os.environ.get(EXEC_CONFIG_FILE_ENV) or None
        try:
            target = durable_job_dependencies()["target_service"].resolve(TargetRequest(
                project_dir=project_dir, local=True, workspace=args.workspace,
                config_file=config_file,
            ))
        except TargetResolutionError as exc:
            die(f"{exc.code}: {exc}")
        project_root = target.project_root

    owner = _core().registry_find_instance(args.resolved_instance) or {}
    # The instance path invokes exec by root and label, so the selected
    # record must belong to the project it was given and carry the effective
    # label. A durable parent names all three; a mismatch means the selectors
    # point at two records.
    if owner:
        # One rule on every path: the project is --project-dir or the cwd's
        # project, and the instance and label (CLI first, then SANDBOX_*) must
        # both name a record of that project.
        _require_selected_owner(
            owner, args.resolved_instance, _exec_selectors(args)[1],
            project_root or (target.project_root if target is not None else None))
    core = _core()
    load_project_config = getattr(core, "load_project_config", None)
    selected = {} if config_file is None else {"config_file": config_file}
    descriptor = load_project_config(owner["root"], label=owner.get("label", "default"), **selected) \
        if owner.get("root") and load_project_config is not None else {}
    managed = descriptor.get("wordpressRuntime", {}).get("mode") == "managed_native"
    if managed:
        execution_request = ExecutionRequest(
            owner["root"], owner.get("label", "default"), "exec", tuple(command),
            args.timeout if args.timeout is not None else 900,
        )
    from sandbox.runtimes.rexenv.composition import is_rexenv_record
    # RexEnv runs argv through its own helper unit, not a Compose container.
    native_exec = managed or is_rexenv_record(owner)
    capability_error = preflight_instance_capability(
        cfg, args.resolved_instance, "exec" if native_exec else "compose.exec",
    )
    if capability_error is not None:
        die(capability_error.message)
    if managed:
        from sandbox.application.context import execute_project
        execution = execute_project(cfg, execution_request)
        data = {"ok": execution.ok, "operation": "exec", "state": execution.state,
                "exit_code": execution.exit_code, **dict(execution.data)}
        if getattr(args, "json", False):
            print(json.dumps(data))
        else:
            print(data.get("stdout", ""), end="")
        if not execution.ok:
            die(data.get("stderr") or data.get("reason", {}).get("message") or
                "managed isolated execution failed")
        return
    timeout = getattr(args, "timeout", None)
    arguments = {"argv": command, **selected}
    if args.in_instance:
        from sandbox.jobs import exec_reaper
        timeout, exhausted = _durable_exec_budget(timeout)
        if exhausted:
            exec_reaper.write_receipt(os.environ.get(_EXEC_RECEIPT_ENV), {
                "state": "not_started", "outcome": "deadline_exceeded", "exit_code": 124})
            print("sandbox: the job deadline leaves no time to run the command and remove its "
                  "container; nothing was started", file=sys.stderr)
            raise SystemExit(124)
    if timeout is not None:
        arguments["timeout"] = timeout
    result = runtime_service(cfg).invoke(OperationRequest(
        project_root=owner.get("root") or project_root, operation="exec",
        label=owner.get("label", "default"), arguments=arguments,
    ))
    if isinstance(result, OperationError):
        die(result.message)
    data = {"ok": result.ok, "operation": result.operation, **dict(result.data)}
    _emit_exec_result(data, as_json=bool(getattr(args, "json", False)))


def cmd_guide(_cfg, args) -> None:
    """Print the no-MCP command catalog, optionally tailored to a project."""
    project_dir = getattr(args, "project_dir", None)
    invocation = _guide_invocation()
    kind = None
    root = None
    if project_dir:
        try:
            project = _core().load_project_config(project_dir)
        except Exception as exc:
            die(f"invalid --project-dir {project_dir!r}: {exc}")
        kind = project.get("kind")
        root = project.get("root")
    else:
        try:
            project = _core().load_project_config(Path.cwd())
        except Exception:
            project = None
        if project:
            kind = project.get("kind")
            root = project.get("root")

    selected = (kind or "compose").lower()
    if selected not in _GUIDES:
        die(f"no CLI guide for project kind {selected!r}")
    commands = [
        {"name": name, "command": _with_invocation(command, invocation), "purpose": purpose}
        for name, command, purpose in _GUIDES[selected]
    ]
    command_catalog = _public_command_catalog(invocation)
    intents = _guide_intents(commands, invocation)
    search = getattr(args, "search", None)
    if search is not None:
        _emit_guide_search(search, intents, command_catalog, selected,
                           as_json=bool(getattr(args, "json", False)))
        return
    payload = {
        "mode": "cli-first",
        "project_kind": selected,
        "project_root": root,
        "skill": f"{invocation} skill show sandbox-cli",
        "commands": commands,
        "intents": intents,
        "command_catalog": command_catalog,
        "command_catalog_exclusions": sorted(GUIDE_INTERNAL_ONLY_COMMANDS),
        "mcp": f"optional; use {invocation} mcp only when an MCP client needs live tools",
    }
    if getattr(args, "json", False):
        print(json.dumps(payload))
        return
    print(f"CLI-first Sandbox guide ({selected})")
    if root:
        print(f"  project: {root}")
    print(f"  skill:   {invocation} skill show sandbox-cli")
    print(f"  search:  {invocation} guide --search <keyword>   (delete, stack, exec, wait, secret, ...)")
    print("  Configured remote execution is the default; use --local deliberately.")
    print("  MCP is optional; for live remote jobs prefer the co-located remote MCP server.")
    print("  Tear down what you start when done (down, instance delete, workspace release,")
    print("  host stack down --confirm) unless asked to keep it; ad-hoc containers use --rm.")
    for group in intents:
        print(f"  {group['title']}:")
        for item in group["recipes"]:
            print(f"    {item['command']}")
            print(f"        {item['purpose']}")
    print("  public command catalog:")
    print("    " + ", ".join(item["name"] for item in command_catalog))


def _guide_intents(commands, invocation: str) -> list[dict]:
    """Group the project-kind commands and the static recipes by intent."""
    groups = []
    for intent, title, recipes in _GUIDE_INTENTS:
        items = [
            {"name": item["name"], "command": item["command"], "purpose": item["purpose"],
             "keywords": item["name"]}
            for item in commands
            if _GUIDE_KIND_INTENT.get(item["name"], "local-dev") == intent
        ]
        items.extend(
            {"command": _with_invocation(command, invocation), "purpose": purpose,
             "keywords": keywords}
            for command, purpose, keywords in recipes
        )
        groups.append({"intent": intent, "title": title, "recipes": items})
    return groups


def _guide_words(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", text.lower()))


def _guide_query_matches(query_words, text: str) -> bool:
    """Every query word must match a word of text, through its synonym group."""
    words = _guide_words(text)
    for query in query_words:
        wanted = {query}
        for group in _GUIDE_SYNONYMS:
            if query in group:
                wanted |= group
        if wanted & words:
            continue
        if len(query) >= 4 and any(word.startswith(query) for word in words):
            continue
        return False
    return True


def _guide_recipe_matches(query_words, intents, *, by_intent: bool) -> list[dict]:
    matches, seen = [], set()
    for group in intents:
        if by_intent and not _guide_query_matches(query_words, f"{group['intent']} {group['title']}"):
            continue
        for item in group["recipes"]:
            text = " ".join((item["command"], item["purpose"], item["keywords"]))
            if item["command"] in seen or not (by_intent or _guide_query_matches(query_words, text)):
                continue
            seen.add(item["command"])
            matches.append({"intent": group["intent"], "command": item["command"],
                            "purpose": item["purpose"]})
    return matches


def _emit_guide_search(search: str, intents, command_catalog, selected: str, *, as_json: bool) -> None:
    query_words = sorted(_guide_words(search))
    if not query_words:
        die("guide --search needs a keyword, for example: guide --search delete")
    # Recipe text wins; an intent name (discover, teardown, ...) selects its
    # whole group only when no single recipe matches.
    matches = _guide_recipe_matches(query_words, intents, by_intent=False) \
        or _guide_recipe_matches(query_words, intents, by_intent=True)
    catalog = [
        item for item in command_catalog
        if _guide_query_matches(query_words, f"{item['name']} {item['aliases']}")
    ]
    found = bool(matches or catalog)
    if as_json:
        print(json.dumps({
            "mode": "cli-first",
            "project_kind": selected,
            "query": search,
            "matches": matches,
            "command_catalog": catalog,
        }))
    else:
        if matches:
            print(f"Recipes matching {search!r}:")
            for item in matches:
                print(f"{item['command']}  # {item['purpose']}")
        if catalog:
            print("Commands (run <command> --help for flags):")
            for item in catalog:
                print(f"  {item['command']:<28} {item['purpose']}")
        if not found:
            print(f"No guide recipe matches {search!r}; run guide without --search for the full list.",
                  file=sys.stderr)
    if not found:
        raise SystemExit(1)


register_specs((
    CommandSpec(name="exec", handler=cmd_exec, configure=configure_exec_parser,
                owner=__name__, scope="instance", required_capability="compose.exec",
                preconfiguration_dispatch=_exec_preconfiguration),
    CommandSpec(name="guide", handler=cmd_guide, configure=configure_guide_parser,
                owner=__name__, scope="global"),
))
