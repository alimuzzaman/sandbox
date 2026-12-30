from __future__ import annotations
import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from functools import wraps
from pathlib import Path
import types as _types
from contextlib import contextmanager
import io
import threading
from contextlib import redirect_stdout, redirect_stderr



from sandbox.core import *  # noqa: F401,F403
from sandbox.core._config import ConfigParseError, ConfigWriteError, _is_cli_process

from sandbox.registry import COMMANDS, COMMAND_SPECS, compose_missing_parsers
from sandbox.application.context import preflight_instance_capability
from sandbox.commands.manifest import (
    BUILTIN_COMMAND_MODULES, JOB_READ_COMMANDS, load_builtin_commands, sufficient_modules,
)
from sandbox.transports.remote_jobs import (
    RemoteJobAdmissionError,
    RemoteJobTransportError,
)



# ``python -X sandbox_all_commands sb ...``: set by _start_again_with_all_commands,
# and unlike an environment variable not inherited by any child process.
_ALL_COMMANDS_OPTION = "sandbox_all_commands"
# Only the real ``sb`` process may load less: an embedding process keeps COMMANDS.
_PARTLY_LOADED = (_is_cli_process() and _ALL_COMMANDS_OPTION not in sys._xoptions
                  and sufficient_modules(sys.argv[1:]) != BUILTIN_COMMAND_MODULES)
load_builtin_commands(sufficient_modules(sys.argv[1:]) if _PARTLY_LOADED else None)


def _start_again_with_all_commands() -> None:
    """Replace this process, before it had any effect, by one that loaded every command."""
    os.execv(sys.executable, [sys.executable, "-X", _ALL_COMMANDS_OPTION, str(ENTRY), *sys.argv[1:]])


def _parse_partly_loaded(parser, argv):
    """Parse for a CLI that did not load every command; any help or error starts again."""
    try:
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            return parser.parse_args(argv)
    except SystemExit:
        _start_again_with_all_commands()
        raise


# Capability gates for historical handlers whose parsers remain in the
# compatibility bridge. New feature-owned commands should put equivalent
# metadata on their CommandSpec instead of extending this table.
# CLI commands with a RexEnv path in sandbox.runtimes.rexenv.dispatch.
REXENV_DISPATCHED = frozenset({"wp", "snapshot", "restore", "reset"})
CLI_CAPABILITIES = {
    "install": "wordpress.cli", "shell": "wordpress.exec",
    "doctor": "wordpress.cli", "server": "wordpress.cli",
    "xdebug": "wordpress.exec", "introspect": "wordpress.cli",
    "wp": "wordpress.cli", "seed": "wordpress.cli",
    "snapshot": "wordpress.snapshot", "restore": "wordpress.restore",
    "reset": "wordpress.reset", "clean": "wordpress.cli",
    "dump": "wordpress.cli", "qm": "wordpress.cli",
    "abilities": "wordpress.abilities", "onboard": "wordpress.cli",
}


class _KVAction(argparse.Action):
    """argparse action for repeatable `--flag k=v` pairs, collected into a dict
    (used by `./sb ci run --matrix-filter php=8.1 --matrix-filter wp=6.4`)."""
    def __call__(self, parser, namespace, values, option_string=None):
        d = getattr(namespace, self.dest, None) or {}
        if "=" not in values:
            parser.error(f"{option_string} expects key=value, got {values!r}")
        k, v = values.split("=", 1)
        d[k] = v
        setattr(namespace, self.dest, d)




def _implied_project_target(instance: str | None, label: str | None):
    """The exact project and registry label a bare `apply` clearly meant.

    A named instance is the strongest signal — the registry knows which project
    owns it and which label identifies it. Otherwise, standing inside a
    registered project means that project. Returns (root, label, source) or
    (None, None, None) when neither applies, which keeps the historical
    whole-sandbox behaviour for `./sb apply` run outside any project.
    """
    sc = _core()
    if instance:
        entry = sc.registry_find_instance(instance) or {}
        root = entry.get("root")
        target_label = entry.get("label")
        if root and target_label and Path(root).is_dir():
            return str(root), target_label, f"registered target of instance '{instance}'"
        return None, None, None
    try:
        root = sc.find_project_root(Path.cwd())
    except Exception:
        return None, None, None
    entry = sc.registry_get(str(root), label=label) if root else None
    target_label = entry.get("label") if entry else None
    if root and target_label:
        return str(root), target_label, "current working directory"
    return None, None, None


def _global_label_before_subcommand(argv: list[str]) -> str | None:
    """Recover a global ``--label`` that argparse subparser defaults may hide.

    A few historical subparsers own a semantic label option.  For the common
    instance-routing commands the top-level spelling must remain valid before
    the command as well as after it; parse the unambiguous pre-command token
    here and restore it after argparse has composed the namespace.
    """
    command_names = set(COMMANDS) | {"apply"}
    index = 0
    while index < len(argv):
        token = argv[index]
        if token == "--":
            break
        if token == "--label" and index + 1 < len(argv):
            # The next token is the option value, even when it happens to
            # share a command name (e.g. ``--label status ensure``).
            return argv[index + 1]
        if token.startswith("--label="):
            return token.split("=", 1)[1]
        if token in command_names:
            break
        index += 1
    return None


_LOCAL_NOTICE_COMMANDS = frozenset({"test", "e2e", "ci", "exec", "job-start"})


def _local_selection_notice(args) -> None:
    """An explicit ``--local`` submission while the project's declared remote
    is not ready says so on stderr (spec 063 FR-022). Skipped inside a durable
    job: a remote runtime runs its co-located ``--local`` children there, and
    the controller's declaration means nothing on that host."""
    if args.cmd not in _LOCAL_NOTICE_COMMANDS or getattr(args, "local", False) is not True:
        return
    if os.environ.get("SANDBOX_DURABLE_JOB_ID"):
        return
    # The handlers fall back to the working directory, and so does the notice.
    project_dir = getattr(args, "project_dir", None) or os.getcwd()
    from sandbox.readiness import notice
    try:
        found = notice.local_notice(project_dir,
                                    config_file=getattr(args, "config_file", None))
    except Exception:
        return
    if found:
        print(notice.human_notice(found), file=sys.stderr)


def _dispatch_remote_admission_error(exc: RemoteJobAdmissionError, args) -> None:
    """Render the transport's bounded admission envelope at the CLI edge."""
    payload = exc.to_payload()
    if bool(getattr(args, "json", False)):
        print(json.dumps(payload, sort_keys=True, separators=(",", ":")))
    else:
        recovery = payload.get("recovery") or {}
        guidance = recovery.get("guidance")
        suffix = f" {guidance}" if isinstance(guidance, str) and guidance else ""
        target = payload.get("target")
        remote = target.get("remote") if isinstance(target, dict) else None
        remedy = payload.get("remedy")
        if isinstance(remedy, str) and remedy.startswith("./sb "):
            # A readiness refusal (spec 063) names its own remedy.
            suffix += f" Remedy: {remedy}."
        elif isinstance(remote, str) and re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", remote):
            suffix += f" Recovery: run ./sb remote docker-pool {remote} --json."
        # A storage-floor refusal (spec 066) carries its numbers in detail.
        detail = payload.get("detail")
        message = detail if isinstance(detail, str) and detail else payload["error"]
        print(
            f"error: {message} ({payload['code']})."
            f"{suffix}",
            file=sys.stderr,
        )
    raise SystemExit(1)


def _dispatch_remote_transport_error(exc: RemoteJobTransportError, args) -> None:
    """Render a bounded remote control failure instead of leaking a traceback."""
    payload = exc.to_payload(
        remote=getattr(args, "remote", None),
        operation=getattr(args, "cmd", None),
    )
    if bool(getattr(args, "json", False)):
        print(json.dumps(payload, sort_keys=True, separators=(",", ":")))
    else:
        suffix = (
            "No remote job receipt was established; retrying the same command is safe."
            if payload.get("retryable")
            else "No remote job receipt was established; inspect remote state before retrying."
        )
        from sandbox.application.job_wait import lookup_hint
        print(
            f"error: {payload['error']} ({payload['code']}). {suffix}{lookup_hint(payload)}",
            file=sys.stderr,
        )
    raise SystemExit(1)


# Read-only job commands: a timeout there changed nothing, so it is safe to retry.
_READ_ONLY_JOB_COMMANDS = JOB_READ_COMMANDS


def _transient_remote_error(exc: BaseException, args) -> RemoteJobTransportError | None:
    """A typed transport error for a known remote failure raised below the
    transport boundary, else None (the exception propagates unchanged).

    These used to reach the user as a traceback with nothing a caller could
    parse. ``retryable`` is true only for failures that a retry can clear.
    """
    try:
        from sandbox.core._remote import RemoteHomeResolutionTimeout, SourceNotGitCheckout
        from sandbox.core.remote_materialization import (
            RemoteMaterializationBusy, RemoteMaterializationDiskFull)
        from sandbox.remote_runtime.execution_capabilities import ExecutionCapabilityUnavailable
    except ImportError:
        return None
    detail = None
    if isinstance(exc, RemoteHomeResolutionTimeout):
        code, message, retryable = "remote_home_resolution_timeout", str(exc), True
    elif isinstance(exc, SourceNotGitCheckout) and (
        getattr(args, "cmd", None) == "job-start" or getattr(args, "remote", None)
    ):
        # The message names the local path; the fixed text does not.
        code, message, retryable = exc.error_code, exc.public_message, False
    elif isinstance(exc, RemoteMaterializationBusy):
        # Nothing was accepted. A holder at work releases the lock soon; an
        # unsettled operation must be inspected, a plain retry does not clear it.
        code, message, retryable = "remote_materialization_busy", str(exc), exc.live
        operation_id = getattr(exc, "operation_id", None)
        if operation_id is not None:
            detail = {"operation_id": operation_id}
    elif isinstance(exc, RemoteMaterializationDiskFull):
        code, message, retryable = "remote_disk_full", str(exc), False
    elif isinstance(exc, ExecutionCapabilityUnavailable):
        # Only a transient pre-acceptance probe failure is retryable; a
        # changed identity, a refusal or a missing contract is not.
        mapped = RemoteJobTransportError(str(exc), retryable=exc.retryable,
                                         detail={"reason": exc.reason})
        mapped.code = exc.code
        return mapped
    elif (isinstance(exc, subprocess.TimeoutExpired) and getattr(args, "remote", None)
          and getattr(args, "cmd", None) in _READ_ONLY_JOB_COMMANDS):
        # The expired command line can name private paths: never echo it.
        code, retryable = "remote_control_timeout", True
        message = f"a remote control call timed out after {int(exc.timeout or 0)} seconds"
    else:
        return None
    mapped = RemoteJobTransportError(message, retryable=retryable, detail=detail)
    mapped.code = code
    return mapped


def _explicit_global_label(argv: list[str]) -> str | None:
    """Return a parser-level label supplied before passthrough arguments.

    ``argparse.REMAINDER`` commands (notably ``wp`` and ``test``) may carry a
    child command's own ``--label`` after ``--``.  Stop at that delimiter so
    child arguments cannot be mistaken for Sandbox instance-selection intent.
    Semantic labels owned by ``domains``/``native``/``vrdiff`` are filtered by
    the caller; this helper only answers whether the global spelling appeared.
    """
    for index, token in enumerate(argv):
        if token == "--":
            break
        if token == "--label" and index + 1 < len(argv):
            return argv[index + 1]
        if token.startswith("--label="):
            return token.split("=", 1)[1]
    return None


def _explicit_global_option(argv: list[str], option: str) -> bool:
    """Return whether a top-level selector option appeared in ``argv``.

    Setup has no passthrough payload, but keeping the ``--`` boundary here
    makes this helper safe to reuse for commands whose child arguments may
    contain a similarly named option.
    """
    prefix = f"{option}="
    for token in argv:
        if token == "--":
            break
        if token == option or token.startswith(prefix):
            return True
    return False


def _die_status_resolution(args, code: str, message: str, hint: str) -> None:
    """Return a parseable context error for machine-readable local status."""
    if args.cmd == "status" and getattr(args, "json", False):
        print(json.dumps({
            "ok": False,
            "error": {"code": code, "message": message, "hint": hint},
        }, sort_keys=True))
        raise SystemExit(2)
    die(f"{message} {hint}", 2)


_TEST_ROUTING_OPTIONS = {
    "--project-dir": True,
    "--config-file": True,
    "--label": True,
    "--instance": True,
    "--provision-only": False,
    "--local": False,
    "--remote": True,
    "--workspace": True,
    "--timeout": True,
    "--output-profile": True,
    "--json": False,
    "--wait": False,
}
_TEST_MODE_OMITTED_SENTINEL = "__sandbox_test_mode_omitted__"


def _normalize_test_routing_options(argv: list[str]) -> list[str]:
    """Move Sandbox-owned ``test`` options ahead of its optional mode.

    The test parser deliberately uses ``argparse.REMAINDER`` so PHPUnit
    arguments can be forwarded verbatim after ``--``.  Argparse consequently
    treats a Sandbox option written after the positional mode as child input:
    ``sb test unit --project-dir DIR`` used to send ``--project-dir`` to
    PHPUnit.  Normalize only the known Sandbox options before parsing, and
    stop at the child delimiter so a PHPUnit flag with the same spelling is
    never rewritten.
    """
    command_index = None
    index = 0
    while index < len(argv):
        token = argv[index]
        if token == "--":
            break
        if token == "test":
            command_index = index
            break
        if token in {"--instance", "--label"}:
            index += 2
            continue
        if token.startswith("--instance=") or token.startswith("--label="):
            index += 1
            continue
        # The first non-global token is the top-level command.  Do not scan
        # values owned by another command (for example ``ci run --job test``)
        # and mistake them for the top-level ``test`` command.
        break
    if command_index is None:
        return argv

    tokens = list(argv)
    delimiter = next(
        (index for index in range(command_index + 1, len(tokens))
         if tokens[index] == "--"),
        len(tokens),
    )
    mode_index = None
    unknown_option = False
    index = command_index + 1
    while index < delimiter:
        token = tokens[index]
        option = token.split("=", 1)[0] if token.startswith("--") else None
        takes_value = _TEST_ROUTING_OPTIONS.get(option)
        if takes_value is not None:
            if takes_value and "=" not in token:
                index += 2
            else:
                index += 1
            continue
        if not token.startswith("-"):
            mode_index = index
            break
        # An unknown option before the mode belongs to argparse's normal
        # error path. Do not guess at its arity or move anything around it.
        unknown_option = True
        index += 1
    if mode_index is None:
        # With an optional positional followed by argparse.REMAINDER, the
        # parser treats the first child flag after `--` as the mode. Insert a
        # private sentinel only when every pre-delimiter token was a known
        # Sandbox option; main() converts it back to None after parsing, so
        # configured/auto mode resolution keeps its existing semantics.
        if delimiter < len(tokens) and not unknown_option:
            return tokens[:delimiter] + [_TEST_MODE_OMITTED_SENTINEL] + tokens[delimiter:]
        return argv

    before_mode = tokens[command_index + 1:mode_index]
    after_mode = tokens[mode_index + 1:delimiter]
    moved: list[str] = []
    remaining: list[str] = []
    index = 0
    while index < len(after_mode):
        token = after_mode[index]
        option = token.split("=", 1)[0] if token.startswith("--") else None
        takes_value = _TEST_ROUTING_OPTIONS.get(option)
        if takes_value is None:
            remaining.append(token)
            index += 1
            continue
        if takes_value and "=" not in token:
            if index + 1 >= len(after_mode):
                # Leave a missing value for argparse to report accurately.
                remaining.append(token)
                index += 1
                continue
            moved.append(token)
            moved.append(after_mode[index + 1])
            index += 2
        else:
            moved.append(token)
            index += 1

    normalized = (
        tokens[:command_index + 1]
        + before_mode
        + moved
        + [tokens[mode_index]]
        + remaining
        + tokens[delimiter:]
    )
    return normalized


def _project_observation_route(args) -> tuple[bool, bool]:
    """Classify the two explicit project-root lifecycle observation routes.

    A project-root remote observation is an outer controller request: the named
    remote owns target resolution and the staged checkout is only an input to
    that control plane. A direct remote-instance observation is also outer,
    but targets the named inner instance without a checkout. A local
    observation is the inverse: the co-located CLI owns the instance lookup,
    but the explicit staged root (not the controller cwd) is authoritative.
    The project-dir form is local by default; ``--local`` remains an explicit,
    backwards-compatible spelling rather than a required switch.
    Keeping this classification in one small seam prevents the ordinary
    instance gate from accidentally handling either form.
    """
    observation = (
        getattr(args, "cmd", None) in {"status", "logs"}
        and bool(getattr(args, "project_dir", None))
    )
    direct_remote_instance = (
        getattr(args, "cmd", None) in {"status", "logs"}
        and bool(getattr(args, "remote", None))
        and not bool(getattr(args, "local", False))
        and bool(getattr(args, "instance", None))
        and not bool(getattr(args, "project_dir", None))
    )
    return (
        (observation or direct_remote_instance)
        and bool(getattr(args, "remote", None))
        and not bool(getattr(args, "local", False)),
        observation
        and not bool(getattr(args, "remote", None)),
    )


def _wp_timeout(value: str) -> int:
    """Parse the bounded synchronous ``sb wp`` timeout."""
    try:
        timeout = int(value)
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError(
            "--timeout must be an integer from 1 to 3600 seconds"
        )
    if not 1 <= timeout <= 3600:
        raise argparse.ArgumentTypeError(
            "--timeout must be an integer from 1 to 3600 seconds"
        )
    return timeout


def _cli_version() -> str:
    """Read the checked-in CLI version without loading machine state."""
    try:
        value = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        value = "unknown"
    return value or "unknown"


def _config_parse_error_boundary(function):
    @wraps(function)
    def wrapped(*args, **kwargs):
        try:
            return function(*args, **kwargs)
        except (ConfigParseError, ConfigWriteError) as exc:
            if "--json" in sys.argv[1:]:
                print(json.dumps(exc.to_payload(), sort_keys=True))
            else:
                print(f"Error: {exc}", file=sys.stderr)
            raise SystemExit(2)
    return wrapped


def _consume_strict_runtime(argv: list[str]) -> list[str]:
    """Spec 061 FR-007: ``--strict-runtime`` anywhere before ``--`` turns on
    strict mode for this process (and children) via SANDBOX_STRICT_RUNTIME."""
    from sandbox.remote_runtime.verdict import STRICT_ENVIRONMENT
    out, strict, passthrough = [], False, False
    for arg in argv:
        if arg == "--":
            passthrough = True
        if not passthrough and arg == "--strict-runtime":
            strict = True
            continue
        out.append(arg)
    if strict:
        os.environ[STRICT_ENVIRONMENT] = "1"
    return out


def _selection_argv(argv):
    """Pure parser normalization; strict intent stays in forwarded argv."""
    result, passthrough = [], False
    for value in _normalize_test_routing_options(list(argv)):
        if value == '--':
            passthrough = True
        if not passthrough and value == '--strict-runtime':
            continue
        result.append(value)
    return result


def _forwarded_cli_argv(argv, *, strict):
    values = tuple(_normalize_test_routing_options(list(argv)))
    head = values[:values.index('--')] if '--' in values else values
    if strict and '--strict-runtime' not in head:
        return ('--strict-runtime', *values)
    return values


@_config_parse_error_boundary
def main(*, invocation_started_monotonic: float | None = None, release_checkout=None):
    if invocation_started_monotonic is None:
        invocation_started_monotonic = time.monotonic()
    p = argparse.ArgumentParser(
        prog="sandbox",
        description="Sandbox — real WP runtime for designers, devs, QA.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""\
Quick start:
  ./sb setup               boot docker, install WP, build MCP, register the
                           single `sandbox` MCP server with Claude

Per-project (each plugin carries its own sandbox.config.json):
  cd <plugin-repo>
  ./sb init                scaffold config + boot a per-dir instance + harness
  ./sb test                run the plugin's phpunit tests
  ./sb ensure              just boot/refresh this project's instance
  ./sb doctor              audit everything is healthy
""",
    )
    p.add_argument(
        "--version", action="version", version=f"%(prog)s {_cli_version()}",
        help="show the checked-in Sandbox CLI version and exit",
    )
    p.add_argument(
        "--strict-runtime", action="store_true",
        help="require the exact installed remote runtime revision and hold a "
             "visible pin on the remote while acting (also SANDBOX_STRICT_RUNTIME=1); "
             "accepted anywhere on the command line",
    )
    sub = p.add_subparsers(dest="cmd")

    sp = sub.add_parser("client-update", help="update the Sandbox CLI from origin/main")
    sp.add_argument("action", choices=("now", "schedule", "disable"), nargs="?", default="now")

    sp = sub.add_parser("setup", help="One-shot: boot, install WP, build MCP, wire Claude")
    sp.add_argument("--no-pick", action="store_true",
                    help="skip the post-setup plugin picker (CI / re-run)")
    sp.add_argument("--no-domain", action="store_true",
                    help="skip clean-URL proxy setup (stay on localhost:<port>)")
    sp.add_argument("--server", action="store_true",
                    help="headless/server mode: no proxy/Claude/browser; reach "
                         "it via an SSH tunnel to localhost")
    sp.add_argument("--no-instances", action="store_true",
                    help="don't boot/install any WordPress instance — just "
                         "prepare the CLI + MCP. Create sites later from the "
                         "web UI or with ./sb instance create <name>.")
    ap = sub.add_parser("apply",
        help="With --project-dir: reconcile a project instance in place "
             "(no data loss). Without: alias for setup — re-apply sandbox.yml")
    ap.add_argument("--no-pick", action="store_true")
    ap.add_argument("--creation-context-json", default=None,
        help="closed nonsecret creation context bound to the original request")
    ap.add_argument("--expected-incarnation", default=None,
        help="refuse if the selected instance incarnation differs")
    ap.add_argument("--project-dir", dest="project_dir", default=None,
        help="reconcile this project's running instance with its current "
             "config (constants/plugins/themes/multisite) without dropping the DB")
    ap.add_argument("--config-file", dest="config_file", default=None,
        help="project-relative path to an explicit sandbox.config.json/yml/yaml; "
             "requires --project-dir")
    ap.add_argument("--json", action="store_true",
        help="print the reconciled instance record as JSON (for the MCP server)")
    ap.add_argument("--label", default=argparse.SUPPRESS,
        help="which of --project-dir's instances to reconcile, when it owns "
             "more than one (multi-instance-per-root); default: the sole/"
             "default instance")

    cn = sub.add_parser("connect",
        help="Save credentials for an integration (fb/fluentboards/gh/github)")
    cn.add_argument("target", nargs="?",
                    help="fb, fluentboards, gh, or github (omit to list)")
    cn.add_argument("-n", "--non-interactive", action="store_true",
                    help="read values from env vars instead of prompting "
                         "(FLUENTBOARDS_URL/EMAIL/APP_PASSWORD, GITHUB_ORG)")
    # Lifecycle owns these parsers and handlers.  Keeping registration beside
    # the implementation prevents new lifecycle flags from enlarging this
    # compatibility composition root.
    from sandbox.commands.lifecycle import configure_parser as configure_lifecycle_parser
    configure_lifecycle_parser(sub)

    w = sub.add_parser("wp", help="Run any wp-cli command")
    wp_target = w.add_mutually_exclusive_group()
    wp_target.add_argument("--local", action="store_true",
                           help="explicitly select the local WordPress runtime")
    wp_target.add_argument("--remote",
                           help="run against this provisioned remote's existing deployed WordPress instance")
    w.add_argument("--project-dir", default=None,
                   help="project directory whose registered instance should run wp-cli")
    w.add_argument("--allow-missing", action="store_true",
                   help="for `option get KEY` or explicit `plugin deactivate`, report absent targets without masking them")
    w.add_argument("--stack", default=None, metavar="SLUG",
                   help="with --remote: run wp in this hosted stack through `host exec` (one call)")
    w.add_argument("--service", default=None, metavar="SERVICE",
                   help="with --stack: the stack's Compose service that has wp (default: wordpress)")
    w.add_argument("--json", action="store_true",
                   help="with --stack: print the host exec JSON result")
    from sandbox.hosting.host_exec_options import add_stdin_arguments
    add_stdin_arguments(w, "with --stack")
    wp_options = w.add_mutually_exclusive_group()
    wp_options.add_argument("--async", dest="run_async", action="store_true",
                            help="run as a background job (spec 004) — prints a job id")
    wp_options.add_argument("--timeout", type=_wp_timeout, default=60,
                            help="synchronous wait bound in seconds (default: 60; 1-3600)")
    w.add_argument("passthrough", nargs=argparse.REMAINDER)

    s = sub.add_parser("seed", help="Import a WXR from runtime/seeds/")
    s.add_argument("file")

    jb = sub.add_parser("job", help="Inspect/kill a background wp job (spec 004)")
    jb.add_argument("job_id")
    jb.add_argument("--follow", action="store_true", help="stream output until done")
    jb.add_argument("--kill", action="store_true", help="terminate the job")
    jbs = sub.add_parser("jobs", help="List background wp jobs")
    jbs.add_argument("--prune", action="store_true", help="remove old job artifacts")

    aj = sub.add_parser("async-job",
        help="Poll/follow/kill a background e2e/ci run started with --async "
             "(NOT instance-scoped, unlike `job`/`jobs`)")
    aj.add_argument("job_id")
    aj.add_argument("--follow", action="store_true", help="stream output until done")
    aj.add_argument("--kill", action="store_true", help="terminate the job")
    aj.add_argument("--offset", type=int, default=0,
        help="byte offset for incremental output (default: 0, full output so far)")
    aj.add_argument("--json", action="store_true", help="print status as JSON")

    dp = sub.add_parser("dump", help="Tail/clear the dump()/dd() log (spec 007)")
    dp.add_argument("--follow", action="store_true")
    dp.add_argument("--clear", action="store_true")
    qm = sub.add_parser("qm", help="Capture Query Monitor data for a URL; `off` deactivates it (spec 007)")
    qm.add_argument("url", nargs="?", default="/")
    qm.add_argument("--clear", action="store_true")
    qm.add_argument("--collectors", help="comma-separated Query Monitor collector ids to return")

    sk = sub.add_parser("skill", help="Author/list skills (spec 006)")
    sk.add_argument("action", choices=["list", "write", "edit", "delete", "show"])
    sk.add_argument("slug", nargs="?")
    sk.add_argument("--title")
    sk.add_argument("--desc")
    sk.add_argument("--scope", choices=["project", "personal", "sandbox"])
    sk.add_argument("--file", help="body file, or '-' for stdin")
    sk.add_argument("--on-conflict", dest="on_conflict", choices=["fail", "replace", "rename"])
    sk.add_argument("--enable", dest="enable", action="store_true", default=True)
    sk.add_argument("--disable", dest="enable", action="store_false")
    sk.add_argument("--project-dir", dest="project_dir", default=None,
        help="project directory (default: current directory)")

    v = sub.add_parser("visit",
        help="Load a URL in headless Chromium and report DOM/console/iframes as JSON")
    v.add_argument("passthrough", nargs=argparse.REMAINDER,
        help="<url> [--check-iframes] [--screenshot PATH] [--full-page] "
             "[--width N] [--height N] [--timeout S] [--wait-until COND]")

    mg = sub.add_parser("migrate",
        help="Relocate all machine-state under the per-user base $SANDBOX_HOME (spec 009)")
    mg_mode = mg.add_mutually_exclusive_group()
    mg_mode.add_argument("--apply", action="store_true",
        help="Perform the migration (default is a dry-run plan)")
    mg_mode.add_argument("--dry-run", action="store_true",
        help="Print the migration plan without changing state (the default)")
    mg.add_argument("--force", action="store_true",
        help="Re-verify/regenerate an already migrated base; never merges conflicts")
    mg.add_argument("--finalize", action="store_true",
        help=argparse.SUPPRESS)  # internal: post-move re-exec pass
    hm = sub.add_parser("home",
        help="Show the $SANDBOX_HOME base, or relocate it: `./sb home <dir>`")
    hm.add_argument("--json", action="store_true",
        help="emit the base, runtime, config, and feedback paths as JSON")
    hm.add_argument("dir", nargs="?", help="new base directory to relocate to")


    sub.add_parser("selftest", help="Run the sandbox tooling's own unit tests (tests/)")

    f = sub.add_parser("focus",
        help="Set/show which plugin Claude defaults to working on")
    f.add_argument("slug", nargs="?")
    f.add_argument("--clear", action="store_true")
    f.add_argument("--here", action="store_true",
        help="Focus here WITHOUT clearing the same plugin's focus on other "
             "instances (override the one-plugin-one-instance invariant).")

    sub.add_parser("mcp-install", help="Install Python deps for wp-mcp")
    cl = sub.add_parser("claude",
        help="Launch `claude` with sandbox + focused plugin context guaranteed loaded")
    cl.add_argument("--write-config", action="store_true",
        help="Instead of launching, (re)write the project-local .mcp.json.")
    cl.add_argument("passthrough", nargs=argparse.REMAINDER,
        help="Extra args forwarded to the underlying `claude` invocation.")

    sn = sub.add_parser("snapshot", help="Save DB + uploads to runtime/snapshots/")
    sn.add_argument("name")
    sn.add_argument("--force", action="store_true", help="overwrite if exists")
    sn.add_argument("--db-only", dest="db_only", action="store_true",
                    help="capture only the DB (skip uploads) — spec 008")

    re_ = sub.add_parser("restore", help="Restore a saved snapshot")
    re_.add_argument("name")
    re_.add_argument("--yes", action="store_true",
                     help="confirm dropping the current DB before restore")

    sub.add_parser("snapshots", help="List saved snapshots")

    rs = sub.add_parser("reset", help="Reset DB to the post-install @install baseline (spec 008)")
    rs.add_argument("--yes", action="store_true", help="skip the confirmation prompt")
    rs.add_argument("--rebaseline", action="store_true", help="re-capture the baseline from the current DB")
    xd = sub.add_parser("xdebug", help="Toggle Docker Xdebug or report Herd host status")
    xd.add_argument("state", choices=["on", "off", "status"])

    ab = sub.add_parser("abilities", help="Toggle the in-instance WP Abilities layer (spec 003)")
    ab.add_argument("state", choices=["on", "off", "status", "connect"])

    isp = sub.add_parser("introspect",
        help="Dump live block/widget/shortcode registries to runtime/cache/*.json")
    isp.add_argument("target", nargs="?", default="all",
                     choices=["blocks", "widgets", "shortcodes", "all"])

    c = sub.add_parser("clean", help="Stop + wipe DB volume")
    c.add_argument("--yes", action="store_true")

    isc = sub.add_parser("instances",
        help="List defined sandbox instances + their status + ports")
    isc.add_argument("--project-dir", dest="project_dir", default=None,
        help="filter to one project root's instance(s) — useful once a root "
             "owns more than one labelled instance")
    isc.add_argument("--json", action="store_true", help="print the instance inventory as JSON")
    instances_target = isc.add_mutually_exclusive_group()
    instances_target.add_argument(
        "--local", action="store_true",
        help="list instances on this machine (the default)",
    )
    instances_target.add_argument(
        "--remote", metavar="NAME",
        help="list instances on one registered provisioned remote",
    )

    sub.add_parser("dashboard",
        help="Interactive TUI to view + manage all instances")
    sub.add_parser("ui", help="Alias for dashboard")

    web = sub.add_parser("web",
        help="Serve the browser dashboard (this machine only, or the tailnet with --host tailscale)")
    web.add_argument("--desktop-managed", action="store_true",
        help="serve a private loopback dashboard for the desktop app until its input pipe closes")
    web.add_argument("--host", action="append", default=None,
        help="address to listen on: an IP, or 'tailscale' for this machine's tailnet "
             "address, which gives every tailnet device full control; repeat to listen "
             "on several (default 127.0.0.1)")
    web.add_argument("--port", type=int, default=8765,
        help="port to listen on (default 8765)")
    web.add_argument("--exact-port", action="store_true",
        help="bind only --port (no scan); used by the snapshot-bridge auto-start")
    web.add_argument("--open", action="store_true",
        help="open the dashboard in your browser on start")
    web.add_argument("--allow-host", action="append", default=None, metavar="NAME",
        help="also accept this host name (repeatable), e.g. a tailnet-only proxy name; "
             "honoured only on a tailnet address, with Origin https://NAME")

    mcp_p = sub.add_parser("mcp",
        help="Run the MCP server over stdio (register: claude mcp add --scope user sandbox -- ./sb mcp)")
    mcp_p.add_argument("--project-dir", default=None,
        help="scope the catalog to this project's runtime (hides irrelevant tools)")
    mcp_p.add_argument("--transport", choices=["stdio", "streamable-http"], default="stdio",
        help="stdio (default, local use) or streamable-http (spec 014 remote "
             "hosting -- started by `./sb remote provision` on the VPS, never "
             "invoked directly for local use)")
    mcp_p.add_argument("--bind", default=None,
        help="(--transport=streamable-http only) address to bind, e.g. a "
             "Tailscale interface IP or 127.0.0.1 behind HTTPS — NEVER "
             "0.0.0.0 (spec FR-014)")
    mcp_p.add_argument("--port", type=int, default=None,
        help="(--transport=streamable-http only) port to bind")
    mcp_p.add_argument("--token", default=None,
        help="(--transport=streamable-http only) bearer token required on every "
             "request — minted by `./sb remote provision`, never echoed elsewhere")
    mcp_p.add_argument("--public-url", default=None,
        help="(--transport=streamable-http only) public HTTPS URL when the "
             "server is behind a reverse proxy")

    ts = sub.add_parser("test",
        help="Run plugin unit or integration tests")
    ts.add_argument("mode", nargs="?",
        help="declared Compose mode, or WordPress auto/unit/integration/matrix")
    ts.add_argument("--project-dir", dest="project_dir", default=None,
        help="project directory (default: current directory)")
    ts.add_argument("--config-file", dest="config_file", default=None,
        help="project-relative path to an explicit sandbox.config.json/yml/yaml; "
             "requires --project-dir")
    ts.add_argument("--label", default=argparse.SUPPRESS,
        help="which of --project-dir's instances to test, when it owns more "
             "than one (multi-instance-per-root, e.g. a CI matrix cell); "
             "default: the sole/default instance")
    ts.add_argument("--provision-only", dest="provision_only", action="store_true",
        help="set up the harness but don't run phpunit")
    test_target = ts.add_mutually_exclusive_group()
    test_target.add_argument("--local", action="store_true", help="run a durable local matrix")
    test_target.add_argument("--remote", help="run a durable remote matrix")
    ts.add_argument("--workspace", action="append", default=None,
        help="isolated matrix workspace label (repeat to fan out remote unit/integration tests)")
    ts.add_argument("--timeout", type=int, default=None,
        help="durable matrix/declared-plan deadline (overrides the plan profile)")
    ts.add_argument("--output-profile", default=None,
        help="durable matrix/declared-plan output profile (overrides the plan profile)")
    ts.add_argument("--json", action="store_true",
        help="print the durable remote submission result as JSON")
    ts.add_argument("--wait", action="store_true",
        help="for a remote run: stream the job output and exit with the job's exit code")
    ts.add_argument("passthrough", nargs=argparse.REMAINDER,
        help="args after `--` are passed to phpunit (e.g. --filter foo or tests/Test.php)")

    e2 = sub.add_parser("e2e",
        help="Run Playwright e2e tests with N workers, each against its OWN "
             "fresh WordPress instance (multi-instance-per-root)")
    e2.add_argument("--project-dir", dest="project_dir", default=None,
        help="project directory (default: current directory)")
    e2.add_argument("--workers", type=int, default=2,
        help="number of parallel workers / fresh instances (default: 2)")
    e2.add_argument("--concurrency", type=int, default=None,
        help="cap on simultaneously-booting instances (default: auto, see "
             "docs/ci-e2e-runner-spec.md §2.4)")
    e2.add_argument("--playwright-config", dest="playwright_config", default=None,
        help="path to the project's playwright config, relative to --project-dir "
             "(default: auto-discovered at root/, tests/, test/, e2e/, tests/e2e/)")
    e2.add_argument("--grep", default=None, help="passed to `playwright test --grep`")
    e2.add_argument("--keep-on-fail", dest="keep_on_fail", action="store_true",
        help="preserve a failed worker's instance for inspection instead of tearing it down")
    e2.add_argument("--strict-provision", dest="strict_provision", action="store_true",
        help="abort the whole run if any worker's instance fails to boot "
             "(default: continue with the healthy workers)")
    e2_target = e2.add_mutually_exclusive_group()
    e2_target.add_argument("--local", action="store_true", help="run the E2E coordinator locally")
    e2_target.add_argument("--remote", help="run on a named remote, which needs Node.js; returns when the jobs are accepted, "
             "not when the tests end: run the printed wait command for the result")
    e2.add_argument("--workspace", default=None,
        help="logical remote workspace label; each E2E worker gets an isolated leaf")
    e2.add_argument("--timeout", type=int, default=None,
        help="per-worker playwright timeout in seconds (default: 900)")
    e2.add_argument("--shard-index", type=int, default=None, help=argparse.SUPPRESS)
    e2.add_argument("--shard-total", type=int, default=None, help=argparse.SUPPRESS)
    e2.add_argument("--json", action="store_true",
        help="print the aggregated result as JSON (for the MCP server)")
    e2.add_argument("--async", dest="run_async", action="store_true",
        help="run detached; prints {job_id} immediately — poll with "
             "`./sb async-job <job_id>`")
    e2.add_argument("passthrough", nargs=argparse.REMAINDER,
        help="args after `--` are passed to `playwright test`")

    ci_p = sub.add_parser("ci",
        help="Interpret + run a bounded subset of a GitHub Actions workflow "
             "locally against sandbox instances (see docs/ci-e2e-runner-spec.md)")
    ci_p.add_argument("action", choices=["plan", "preflight", "run"],
        help="'plan': parse + classify only, execute nothing (always safe). "
             "'run': actually execute (run: steps for real; deploy-class "
             "steps skipped by default)")
    ci_p.add_argument("workflow", help="path to a .github/workflows/*.yml file")
    ci_p.add_argument("--project-dir", dest="project_dir", default=None,
        help="project directory for 'run' (default: current directory)")
    ci_p.add_argument("--job", dest="jobs", action="append", default=None,
        help="run only this job id (repeatable); default: all jobs in the file")
    ci_p.add_argument("--matrix-filter", dest="matrix_filter", action=_KVAction,
        default=None, metavar="K=V",
        help="run only matrix cells matching key=value (repeatable)")
    ci_p.add_argument("--if-event", dest="if_event", default=None,
        help="only run if the workflow's `on:` triggers mention this event "
             "(e.g. push, pull_request); otherwise print 'nothing to run' and exit 0")
    ci_p.add_argument("--event", dest="event", default=None,
        help="GitHub event name act simulates (e.g. workflow_dispatch); "
             "default: the --if-event value, else act's default (push)")
    ci_p.add_argument("--label-prefix", dest="label_prefix", default=None,
        help="prefix for the ephemeral per-cell instance labels (default: 'ci')")
    ci_p.add_argument("--concurrency", type=int, default=None,
        help="cap on simultaneously-booting instances (default: auto)")
    ci_p.add_argument("--allow-deploy", dest="allow_deploy", action="store_true",
        help="actually attempt deploy-class steps instead of skipping them "
             "(still requires every referenced secret to resolve; see §3.6)")
    ci_p.add_argument("--list-secrets", dest="list_secrets", action="store_true",
        help="print the secrets this workflow references and exit — no execution")
    ci_p.add_argument("--secrets-stdin", dest="secrets_stdin", action="store_true",
        help="(local run only) read NAME=value secrets for this run from stdin; they "
             "override sandbox.local.yml and all reach act, GITHUB_TOKEN included")
    ci_p.add_argument("--keep-on-fail", dest="keep_on_fail", action="store_true",
        help="preserve a failed cell's instance for inspection instead of tearing it down")
    ci_p.add_argument("--strict-provision", dest="strict_provision", action="store_true",
        help="abort the whole run if any cell's instance fails to boot")
    ci_p.add_argument("--dry-run", dest="dry_run", action="store_true",
        help="same as `ci plan` even when action=run — parse + classify only")
    ci_p.add_argument("--timeout", type=int, default=None,
        help="per-step timeout in seconds (default: 900)")
    ci_p.add_argument("--output-profile", default=None,
        help="durable retained-output presentation profile for remote jobs")
    ci_p.add_argument("--output-limit", dest="output_limit", type=int, default=6000,
        metavar="CHARS",
        help="keep the last CHARS characters of each cell's act output in the result; "
             "0 keeps all of it (default: 6000). Forwarded to --async and remote children")
    ci_p.add_argument("--isolated", action="store_true",
        help="run act with an environment of its own: an allow-listed environment, "
             "empty HOME, XDG config, act config and Docker config, a local Docker "
             "socket only, no Docker socket in jobs, no gh, Docker or Git credentials, "
             "GITHUB_TOKEN empty unless given, and an empty working folder; the JSON "
             "result then says \"isolation\": \"v1\". Local runs only")
    ci_p.add_argument("--act-arg", dest="act_args", action="append", default=None,
        metavar="--OPTION[=VALUE]",
        help="pass one option to act (repeatable; write it as --act-arg=--network=NAME). "
             "Only --container-daemon-socket=-, --container-options-policy=auto|restrict|allow, "
             "--network=NAME (not host) and --no-cache-server. An --isolated act reads no "
             "act config file, so its options come this way")
    ci_p.add_argument("--runtime", choices=("sandbox", "none"), default="sandbox",
        help="CI runtime mode: sandbox provisions a per-cell runtime (default); "
             "none runs act without a WordPress/runtime instance")
    ci_p.add_argument("--json", action="store_true",
        help="print the plan/result as JSON (for the MCP server)")
    ci_p.add_argument("--async", dest="run_async", action="store_true",
        help="(action=run only) run detached; prints {job_id} immediately — "
        "poll with `./sb async-job <job_id>`")
    ci_target = ci_p.add_mutually_exclusive_group()
    ci_target.add_argument("--local", action="store_true", help="force local act execution")
    ci_target.add_argument("--remote", default=None, help="provisioned remote for durable CI control")
    ci_p.add_argument("--workspace", default="ci", help="named reusable CI workspace")
    ci_p.add_argument("--accept-difference", dest="accepted_differences", action="append", default=None,
        help="named act compatibility difference accepted for this preflight (repeatable)")
    ci_p.add_argument("--container-limit", dest="container_limits", action="append", default=None,
        metavar="KEY=VALUE",
        help="cap each act job container (repeatable): memory=2g, cpus=2, pids=512 or "
             "cgroup-parent=NAME.slice; a key left out defaults to memory=3g, cpus=2 and, "
             "on a host with /etc/systemd/system/ci.slice, cgroup-parent=ci.slice")
    ci_p.add_argument("--as-runner", dest="as_runner", action="store_true",
        help="run each act job container as GitHub's runner user (runner, uid 1001, "
             "passwordless sudo) from catthehacker/ubuntu:runner-*; a runs-on with no "
             "runner image refuses (default: the act-* images, as root)")

    pcheck = sub.add_parser("plugin-check",
        help="Run WordPress.org's Plugin Check, gated by a committed baseline "
             "(see docs/plugin-check.md, specs/013-plugin-check/)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""\
--archive needs exact versions in the project's sandbox.config.json:
  "pluginCheck": {"archive": {
    "source": "https://downloads.wordpress.org/plugin/plugin-check.2.0.0.zip",
    "version": "2.0.0", "sha256": "<sha256 of that zip>",
    "wordpressVersion": "6.8.2", "phpVersion": "8.3"}}
""")
    pcheck.add_argument("--project-dir", dest="project_dir", default=None,
        help="project to check (default: current directory)")
    pcheck.add_argument("--update", action="store_true",
        help="rewrite the baseline to match current findings exactly, "
             "instead of gating against it")
    pcheck.add_argument("--archive", default=None, metavar="FILE",
        help="check an exact-release ZIP in a fresh disposable runtime; "
             "the archive target is never installed into the caller instance")
    pcheck.add_argument("--json", action="store_true",
        help="print the result as JSON (for the MCP server)")
    pcheck.add_argument("--timeout", type=int, default=300,
        help="timeout in seconds for wp plugin check (default: 300)")

    zp = sub.add_parser("zip",
        help="Build a distributable plugin zip from .distignore, with guards and a "
             "git build stamp — a wp dist-archive alternative (see docs/plugin-zip.md)")
    zp.add_argument("--project-dir", dest="project_dir", default=None,
        help="project to package (default: current directory)")
    zp.add_argument("--dev", action="store_true",
        help="keep the files .distignore marks development-only (source maps, dev tooling)")
    zp.add_argument("--clean", action="store_true",
        help="ship the declared version verbatim: no branch tag, no build number")
    zp.add_argument("--hash", action="store_true",
        help="append the short commit sha to the stamped version too")
    zp.add_argument("--out", dest="out", default=None,
        help="output directory (default: the dir shared by every worktree of this repo)")
    zp.add_argument("--json", action="store_true",
        help="print the result as JSON (for the MCP server)")

    remote_p = sub.add_parser("remote",
        help="Register/provision/manage remote VPS targets for sandbox instances "
             "(see docs/remote-hosting.md, specs/014-remote-vps-hosting/)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Service actions:\n"
            "  ./sb remote service status NAME [--json]\n"
            "  ./sb remote service diagnostics NAME [--processes] [--json]\n"
            "  ./sb remote service refresh NAME [--json]  # adopt joined service identity locally\n"
            "  ./sb remote service migrate NAME --plan|--confirm [--json]\n"
            "  ./sb remote service releases NAME [--json]  # side-by-side runtime releases\n"
            "  ./sb remote service rollback NAME --plan|--confirm [--json]  # current -> previous\n"
            "  ./sb remote service cleanup-broker NAME --plan|--confirm [--json]\n"
            "  ./sb remote service stop NAME --confirm [--json]\n"
            "\n"
            "Runtime pins (strict mode, spec 061):\n"
            "  ./sb remote pin list NAME [--json]\n"
            "  ./sb remote pin release NAME [--holder HOLDER] [--break-pin HOLDER] [--json]\n"
            "  ./sb remote service migrate NAME --confirm --break-pin HOLDER ...\n"
            "  ./sb remote service migrate NAME --confirm --ignore-job JOB_ID ...\n"
            "\n"
            "Development ranges (spec 063):\n"
            "  ./sb remote network-range propose|list NAME [--json]\n"
            "  ./sb remote network-range assign NAME --cidr CIDR [--subnet-prefix N] [--confirm] [--json]"
            "\n"
            "Readiness (spec 063):\n"
            "  ./sb remote readiness [NAME] [--project-dir DIR] [--json]"
        ))
    remote_p.add_argument("action", choices=["add", "list", "provision", "up", "down", "remove", "set-origin", "set-storage-floor", "set-panel", "rebind-host", "tailscale-ssh", "tailnet-access", "join", "service", "docker-pool", "domains", "plugins", "ssh", "edge", "pin", "network-range", "readiness", "coverage", "materialization"],
        help="add: register a VPS; list: show configured remotes + reachability; "
             "provision: install everything needed on a registered remote (idempotent); "
             "plugins: mirror the local pro-plugin store to the host so every remote "
             "instance offers those slugs on its wp-admin On-Demand page; "
             "set-panel: record where the server's web panel answers (set-panel NAME URL), "
             "so `host stack list` can give each stack's panel_url; "
             "rebind-host: keep recorded deployments valid after this remote's connection changed; "
             "tailscale-ssh: optional status/enable/disable of Tailscale SSH on the remote; "
             "tailnet-access: status/enable/disable letting every tailnet member use the "
             "control service without its token; join: register a server someone else "
             "provisioned, using tailnet membership (join NAME USER@TAILNET-HOST); "
             "up/down: start/stop the remote MCP server; docker-pool: plan/apply "
             "the fixed /24 daemon address pools; domains: list configured "
             "instance and hosted-route domains; remove: forget a remote "
             "locally (never touches the VPS itself); ssh: explicit operator-only "
             "direct SSH escape hatch; edge: report the nginx front door (routes "
             "loaded, conflicts, certificates) or remove one Sandbox route; "
             "coverage: wildcard subdomain hosting status, plan, and enable; "
             "materialization: inspect or reconcile a remote source lock a timed-out sync left")
    remote_p.add_argument("name", nargs="?", default=None,
        help="remote name (required for every action except 'list')")
    remote_p.add_argument("ssh_url", nargs="?", default=None,
        help="SSH connection string (required for 'add')")
    remote_p.add_argument("--zone", default=None,
        help="for `remote coverage`: target DNS zone (e.g. asb.bd)")
    remote_p.add_argument("--enable", action="store_true",
        help="for `remote coverage`: enable zone coverage (use with --plan or --confirm)")
    remote_p.add_argument("--disable", action="store_true",
        help="for `remote coverage`: disable zone coverage (use with --plan or --confirm)")
    remote_p.add_argument("--repair", action="store_true",
        help="for `remote coverage`: repair zone coverage (use with --plan or --confirm)")
    remote_p.add_argument("--renew-certificate", dest="renew_certificate", action="store_true",
        help="for `remote coverage`: force reissue of origin certificate (requires --confirm)")
    remote_p.add_argument("--remove-fallback", dest="remove_fallback", action="store_true",
        help="for `remote coverage`: remove fallback route (requires --confirm)")
    remote_p.add_argument("--release-dependent", dest="release_dependent", default=None,
        help="for `remote coverage`: manually release dependent state key (requires --confirm)")
    remote_p.add_argument("--stop-before-publish", dest="stop_before_publish", action="store_true",
        help="for `remote coverage --enable`: install fallback, verify origin, stop before DNS publish")
    remote_p.add_argument("--resume", action="store_true",
        help="for `remote coverage --enable`: resume an interrupted or expired-lease operation")
    remote_p.add_argument("--control", choices=["https", "tailscale"], default=None,
        help="control-plane transport for 'provision'/'up' (default: Tailscale; "
             "use --control https for public HTTPS)")
    remote_p.add_argument("--control-host", default=None,
        help="public hostname for HTTPS control, e.g. sandbox-control.example.com")
    remote_p.add_argument("--front-door", dest="front_door", choices=["caddy", "nginx"], default=None,
        help="for add/provision: which web server owns public 80/443. caddy (default): "
             "Sandbox installs Caddy; nginx: a host-incumbent nginx stays the front door "
             "and Sandbox manages only /etc/nginx/conf.d/sandbox-*.conf. Refused on a "
             "remote that already hosts routes")
    remote_p.add_argument('--adopt-compatible-revision', action='store_true',
        help='remote service refresh: adopt an observed compatible revision cache on the same pinned owner/machine')
    remote_p.add_argument('--tailnet-only', action='store_true',
        help='remote service refresh: move this pinned owner registration to verified keyless Tailscale SSH')
    remote_p.add_argument("--remove-route", dest="remove_route", default=None,
        help="for `remote edge`: remove one Sandbox nginx route (e.g. host-myproj-production) "
             "and its certificates; requires --confirm")
    remote_p.add_argument("--cidr", default=None,
        help="for `remote network-range assign`: the IPv4 development range to record")
    remote_p.add_argument("--subnet-prefix", dest="subnet_prefix", type=int, default=None,
        help="for `remote network-range assign`: per-network subnet prefix (default 26)")
    remote_p.add_argument("--ipv4", default=None, help="public IPv4 address for hosted DNS records")
    remote_p.add_argument("--gb", "--storage-floor-gb", dest="storage_floor_gb", type=int, default=None,
        help="set-storage-floor: free space (GiB) remote test/job work must leave "
             "for hosted sites; 0 clears it (spec 066)")
    remote_p.add_argument("--ipv6", default=None, help="public IPv6 address for hosted DNS records")
    remote_p.add_argument("--yes", action="store_true",
        help="accept the default Tailscale control-plane choice without prompting")
    remote_p.add_argument("--plan", action="store_true",
        help="for protected remote service actions: show the no-write plan")
    remote_p.add_argument("--confirm", action="store_true",
        help="required for every direct `remote ssh` command (including read-only "
             "commands); also allow protected remote service or Docker-pool mutations")
    remote_p.add_argument("--recover-interrupted", action="store_true",
        help="for `remote docker-pool`: plan/recover only containers proven to have stopped during the latest interrupted transaction")
    remote_p.add_argument("--plan-digest", dest="plan_digest", default=None,
        help="for `remote docker-pool --confirm`: the plan_digest the plan reported; the "
             "apply is refused (docker_pool_plan_changed) if hosted targets or running "
             "containers changed since")
    remote_p.add_argument("--expected-running", type=int, default=None,
        help="required interrupted-recovery assertion: exact pre-transaction running-container count")
    remote_p.add_argument("--expected-removed", type=int, default=0,
        help="interrupted-recovery assertion: baseline containers no longer present in Docker inventory")
    remote_p.add_argument("--recovery-since", default=None,
        help="required UTC transaction-start assertion when no daemon backup exists (YYYY-MM-DDTHH:MM:SSZ)")
    remote_p.add_argument("--force", action="store_true",
        help="for `remote plugins`: re-push the pro-plugin store even when its "
             "content fingerprint is unchanged since the last push")
    remote_p.add_argument("--dry-run", dest="dry_run", action="store_true",
        help="for `remote plugins`: report what would be mirrored, transfer nothing")
    remote_p.add_argument("--project-dir", dest="project_dir", default=None,
        help="for `remote list`: still list every remote, and mark the one this "
             "project selects (runtime.remote in sandbox.config.json) as selected")
    remote_p.add_argument("--json", action="store_true",
        help="print the result as JSON (for the MCP server)")
    remote_p.add_argument("--ssh", action="store_true",
        help="deprecated compatibility flag; SSH diagnostics are rejected")
    remote_p.add_argument("--processes", action="store_true",
        help="with service diagnostics, include a bounded read-only process/app snapshot")
    remote_p.add_argument("--command", default=None,
        help="required with `remote ssh`: exact operator command to run directly "
             "over SSH; that command also requires `--confirm`")
    remote_p.add_argument("--reason", default=None,
        help="required with `remote ssh`: short operator reason for the command")
    remote_p.add_argument("--operation-id", dest="operation_id", default=None,
        help="for `remote materialization`: the original sync's operation id "
             "(default: the one this controller recorded for the project)")
    remote_p.add_argument("--holder", default=None,
        help="for `remote pin release`: the pin holder to release (default: this checkout)")
    remote_p.add_argument("--break-pin", dest="break_pins", action="append", default=[],
        metavar="HOLDER",
        help="acknowledge breaking HOLDER's strict-mode pin: required by a confirmed "
             "`remote service migrate` for every unexpired pin it would break, and by "
             "`remote pin release` of another controller's pin (repeatable)")
    remote_p.add_argument("--ignore-job", dest="ignore_jobs", action="append", default=[],
        metavar="JOB_ID",
        help="for a confirmed `remote service migrate`: proceed although job JOB_ID is "
             "still recorded as unfinished (one whose supervisor is gone and that "
             "cannot be cancelled); re-checked under the job admission lock (repeatable)")
    remote_p.add_argument("--upload-timeout", dest="upload_timeout", type=int,
        default=300, metavar="SECONDS",
        help="SSH runtime-source upload timeout for provision, up, and confirmed "
             "service migration (1-7200 seconds; default 300; packaging stays 300)")

    deploy_p = sub.add_parser("deploy",
        help="Deploy local project state (committed + uncommitted) to a remote "
             "target on demand — one-way, no continuous sync (see docs/remote-hosting.md)")
    deploy_p.add_argument("--project-dir", dest="project_dir", default=None,
        help="project to deploy (default: current directory)")
    deploy_p.add_argument("--remote", dest="remote", required=True,
        help="which registered, provisioned remote to deploy to")
    deploy_p.add_argument("--source-ref", dest="source_ref", default=None,
        help="immutable commit SHA or named ref to deploy; resolves before any remote mutation")
    deploy_p.add_argument("--ensure", action="store_true",
        help="after deploying, boot/refresh the remote project instance")
    deploy_p.add_argument("--expose", action="store_true",
        help="after ensuring, expose the remote instance through public HTTPS")
    deploy_p.add_argument("--domain", default=None,
        help="public hostname for --expose; default is "
             "<label>-<project-slug>.<hosting.public_base_domain>")
    deploy_p.add_argument("--alias", action="append", default=None,
        metavar="HOSTNAME",
        help="extra hostname the exposed instance also answers on (repeatable); "
             "defaults to the project's sandbox.config.json `aliases`")
    deploy_p.add_argument("--stack", default=None, metavar="SLUG",
        help="with --expose, record this site as part of the `sb host stack` SLUG on "
             "--remote, so the web panel lists it under that stack")
    deploy_p.add_argument("--prune-routes", action="store_true",
        help="with --expose, delete remote routes pointing at this instance's "
             "port that are not the current domain or an alias")
    deploy_p.add_argument("--no-pro-plugins", dest="pro_plugins", action="store_false",
        default=True,
        help="skip the automatic pro-plugin store mirror (see `./sb remote plugins`)")
    deploy_p.add_argument("--plugin-slug", default=None,
        help="WordPress-only plugin slug to activate after --ensure; defaults to project slug")
    deploy_p.add_argument("--include", dest="include", action="append", default=None,
        metavar="PATH",
        help="explicitly transfer a relative ignored build artifact such as vendor/ (repeatable; sensitive paths rejected)")
    deploy_p.add_argument("--deploy-timeout", dest="deploy_timeout", type=int,
        default=None, metavar="SECONDS",
        help="bounded remote-home preflight and Git push timeout for this deploy "
             "(1-3600 seconds; default 120; in a durable job the push gets the time the job has left)")
    deploy_p.add_argument("--request-id", default=None,
        help="stable delivery request identity; retained reuse never starts a new attempt")
    deploy_p.add_argument("--verify-timeout", type=int, choices=range(10, 301),
        metavar="10..300", default=None, help="aggregate public verification deadline in seconds")
    deploy_p.add_argument("--json", action="store_true",
        help="print the result as JSON (for the MCP server)")

    host_p = sub.add_parser("host", help="Validate, plan, stage, activate immutable images, apply, recover, refresh only the front-door route (`host refresh-front-door`), sync, diagnose, read logs, or issue a one-time hosting login URL, destroy a hosted target, heal hosted services that exhausted their restarts, run per-slug stacks from a template, run one command in a hosted service (`host exec ... -- ARGV`), publish an app under a tailnet-only HTTPS name (`host tailnet-name add|list|renew|remove`), or make share links (`host share create|list|revoke`)")
    host_p.add_argument("action", choices=["validate", "plan", "status", "diagnose", "stage", "image", "apply", "recover", "retire-delivery", "refresh-front-door", "sync", "logs", "secrets", "login-url", "destroy", "forget", "heal", "stack", "exec", "tailnet-name", "classify", "share", "follow", "busy"])
    host_p.add_argument("image_action", nargs="?",
        choices=["authority", "forward-review", "provision", "verify", "status", "activate", "adopt", "rollback", "recover", "settle", "build-local", "push-local", "storage-admission", "up", "list", "down", "add", "renew", "remove", "ttl", "sweep", "reap", "limits", "create", "revoke", "repair-source", "pause", "resume", "run-now", "kick", "key", "tick", "apply", "status-direct"],
        help="immutable image action, `host stack up|list|down|ttl|sweep|reap|limits`, `host tailnet-name add|list|renew|remove`, `host share create|list|revoke ID|all`, or `host follow add|status|pause|resume|remove|run-now|kick|key`; `host image recover` is distinct from failed-apply `host recover`")
    host_p.add_argument("tailnet_hostname", nargs="?", default=None, metavar="FQDN",
        help="host tailnet-name add|renew|remove: the full hostname (refused for other host actions)")
    host_p.add_argument("--upstream", default=None, metavar="HOST:PORT",
        help="host tailnet-name add: loopback, private or tailnet IPv4 and port the name proxies to")
    host_p.add_argument("--replace-upstream", dest="replace_upstream", action="store_true",
        help="host tailnet-name add: change the upstream of an already published name")
    host_p.add_argument("--public-address", dest="public_address", default=None, metavar="IPV4",
        help="host tailnet-name add/renew: public IPv4 the exposure check probes (default: the remote's SSH host)")
    host_p.add_argument("--acme-server", dest="acme_server", default=None,
        metavar="letsencrypt|letsencrypt-staging|URL",
        help="host tailnet-name add/renew: ACME directory for this call (default: tailnet_names.acme_server)")
    host_p.add_argument("--force", action="store_true",
        help="host tailnet-name renew: reissue even when the certificate is not due")
    host_p.add_argument("--server-held", dest="server_held", action="store_true",
        help="host tailnet-name: act on the names a joined remote's server holds itself "
             "(stack.mail_hostname), as a server job")
    host_p.add_argument('--repair-source', choices=['deployed'], help='repair-source: explicitly use recorded deployed Git objects')
    host_p.add_argument('--repair-plan-digest', help='repair-source: exact plan digest required for confirmation')
    host_p.add_argument('--installed-source-repair', help=argparse.SUPPRESS)
    host_p.add_argument("--template", default=None, metavar="PATH",
        help="host stack up: the committed stack template (sandbox.hosting.yml with a stack: block)")
    host_p.add_argument("--name", default=None, metavar="SLUG",
        help="host stack up/down: the stack slug; host follow: the followed stack's slug; host exec/logs/status/diagnose/refresh-front-door/retire-delivery: a recorded stack to target")
    host_p.add_argument("--ref", default=None, metavar="BRANCH|COMMIT",
        help="host stack up: ref to deploy, resolved on this controller (default: the checkout's HEAD)")
    host_p.add_argument('--server-cli-stack-ref', help=argparse.SUPPRESS)
    host_p.add_argument('--server-cli-source-branch', help=argparse.SUPPRESS)
    host_p.add_argument("--port", action="append", default=None, metavar="NAME=PORT",
        help="host stack up: pin a named stack port (repeatable)")
    host_p.add_argument("--plan", action="store_true",
        help="host stack up: report the render, ports and submission without changing anything")
    host_p.add_argument("--lifetime", default=None, choices=["temporary", "hosted", "permanent"],
        help="host stack up/ttl, host classify: temporary (default, reaped after its TTL or once merged), "
             "hosted (the one canonical dev-branch stack, never reaped) or permanent (never reaped)")
    host_p.add_argument("--ttl", default=None, metavar="36h|14d|2w",
        help="host stack up/ttl, host classify: a temporary stack's time limit (default 3d); "
             "`stack ttl` sets its expiry to now plus this. host follow add: every apply sets the "
             "stack's expiry to this. host share create: the link's "
             "lifetime (default 7d, at most 30d)")
    host_p.add_argument("--stack", dest="stack", default=None, metavar="SLUG",
        help="host share create|list|revoke: the recorded stack")
    host_p.add_argument("--inbox", action="store_true",
        help="host share create|list|revoke: only read-only Mailpit inbox links and their sessions")
    host_p.add_argument("--path", dest="share_path", default=None, metavar="/PREFIX/",
        help="host share create: share one folder (ending in /) or one page instead of the whole site")
    host_p.add_argument("--entry", dest="entry", default=None, metavar="NAME",
        help="host share: the site_gate entry (default: the share block's, or the only one)")
    host_p.add_argument("--owner", default=None, metavar="LABEL",
        help="host stack: the owner label recorded on the remote (default: git config user.name; never an email)")
    host_p.add_argument("--copy", default=None, metavar="COPY_ID",
        help="host stack up: target your own existing copy of this stack from another controller")
    host_p.add_argument("--force-owner", dest="force_owner", action="store_true",
        help="host stack down/ttl, host classify: act on a stack or target another owner holds (recorded)")
    host_p.add_argument("--wait", action="store_true",
        help="host stack up|down, host apply: wait up to 480 s for the job to end and print its result; "
             "exits 1 when it failed, 75 with a resume_cmd when it is still running. "
             "host status|plan --name on a joined remote always wait like this. "
             "host follow kick: wait until the newest commits run; exit 75 = still building, run wait_cmd")
    from sandbox.commands import host_follow_kick
    host_follow_kick.add_arguments(host_p)
    host_p.add_argument("--here", action="store_true",
        help="host stack reap, host login-url, host share, host follow tick, host busy: run on this host itself (the remote side of the --remote form). "
             "host stack up|list|down|ttl|sweep|limits, host apply --confirm, host follow owner commands: "
             "as this host's installed owner, run the server CLI job locally (needs the owner origin record)")
    host_p.add_argument("--trigger", default=None, choices=["scheduled_routine", "stack_reap", "safe_tier"],
        help=argparse.SUPPRESS)
    # host login-url --here: the controller's token hash; the token stays on the controller.
    host_p.add_argument("--token-sha256", dest="token_sha256", default=None, help=argparse.SUPPRESS)
    # host share create --here: the controller has no terminal, so the link goes to its --json.
    host_p.add_argument("--agent-link", dest="agent_link", action="store_true", help=argparse.SUPPRESS)
    host_p.add_argument("--repo", dest="follow_repo", action="append", default=None,
        metavar="NAME=OWNER/REPO@BRANCH",
        help="host follow add: a GitHub repository and the branch to follow (repeatable; the first is the job source)")
    host_p.add_argument("--stack-template", dest="stack_template", default=None, metavar="PATH",
        help="host follow add: the stack template on the remote, starting with {dir} or {repo:NAME}")
    host_p.add_argument("--prepare", default=None, metavar="COMMAND",
        help="host follow add: command run on the remote before each stack up, without a shell; "
             "{dir}, {name}, {repo:NAME} and {commit:NAME} are filled in")
    host_p.add_argument("--prepare-timeout", dest="prepare_timeout", type=int, default=None, metavar="SECONDS",
        help="host follow add: time limit for --prepare (60-7200, default 1200)")
    host_p.add_argument("--attempt", default=None, help=argparse.SUPPRESS)
    host_p.add_argument("--missing-ok", dest="missing_ok", action="store_const", const=True, default=None,
        help="host follow remove: succeed when the follow is already gone, and still remove its clones")
    host_p.add_argument("--checkout", action="append", default=None, metavar="PATH",
        help="host stack sweep: a local checkout to check merges in (repeatable; recorded stacks' checkouts are used too)")
    host_p.add_argument("--per-owner", dest="per_owner", type=int, default=None, metavar="N",
        help="host stack limits: active temporary stacks one owner may hold on the remote (default 5)")
    host_p.add_argument("--total", type=int, default=None, metavar="N",
        help="host stack limits: hosted targets the remote may hold in all (default 40)")
    host_p.add_argument("--min-free-gb", dest="min_free_gb", type=float, default=None, metavar="GB",
        help="host stack limits: free disk a new stack needs on the remote (default 20)")
    host_p.add_argument("--unclassify", action="store_true",
        help="host classify: remove the target's lifetime record (it becomes unclassified and protected)")
    host_p.add_argument("--project-dir", dest="project_dir", default=None,
        help="project containing sandbox.hosting.yml (default: current directory)")
    host_p.add_argument("--project", default=None, help="host heal or image storage-admission: hosted project name")
    host_p.add_argument("--environment", default=None, help="manifest environment name")
    host_p.add_argument("--all", action="store_true",
        help="with validate, check every declared environment")
    host_p.add_argument("--remote", default=None, help="registered remote for plan/apply")
    host_p.add_argument("--target", default=None, metavar="PROJECT/ENVIRONMENT",
                        help="host destroy/heal: the recorded target (no manifest needed); host exec/logs/status/diagnose/refresh-front-door/retire-delivery: the recorded target, a stack's rendered manifest when one matches")
    host_p.add_argument("--clear-fenced", action="store_true",
                        help="host destroy: remove a target still fenced by a stale apply or recovery record")
    host_p.add_argument("--confirm", action="store_true",
        help="allow protected host apply, a front-door refresh, or separately confirmed edge continuation")
    host_p.add_argument("--revision", default=None,
        help="exact Git revision for `host image build-local` (default: HEAD)")
    host_p.add_argument("--receipt-version", choices=["v1", "v2"], default="v1",
        help="build-local archive contract (v2: one shared bundle; default v1)")
    host_p.add_argument("--receipt", default=None, metavar="PATH",
        help="local build receipt for `host image push-local` or read-only `storage-admission`")
    host_p.add_argument("--local-images", default=None, metavar="DIGEST",
        help="immutable remote local-image receipt for `host apply`")
    host_p.add_argument("--timeout", type=int, default=None, metavar="SECONDS",
        help="bounded local image build or aggregate transfer timeout; host exec: 1-3600 seconds, default 300; "
             "other commands on a joined server or with --here: the limit of their job")
    host_p.add_argument("--artifact-timeout", type=int, default=None, metavar="SECONDS",
        help="per-artifact local image transfer timeout")
    host_p.add_argument("--upload-streams", type=int, default=None, metavar="N",
        help="v2 push-local data streams: 1–8, default 8; explicit serial fallback 1")
    host_p.add_argument("--purge-edge-cache", action="store_true",
        help="with an approved manifest policy, purge all Cloudflare edge cache zones")
    host_p.add_argument("--allow-zone-ssl-change", action="store_true",
        help="acknowledge a zone-wide Cloudflare SSL mode change")
    host_p.add_argument("--allow-record-overwrite", action="store_true",
        help="allow overwriting drifted DNS records")
    host_p.add_argument("--query", default=None, metavar="TEXT",
        help="host stack list/status --all: keep rows whose slug, project, environment, compose project, hostname or URL contains TEXT")
    host_p.add_argument("--lock-wait", type=int, default=600, metavar="SECONDS",
        help="how long host apply waits for another apply's host lock (1-3600, default 600)")
    host_p.add_argument("--set", dest="set_secret", default=None, metavar="SECRET_KEY",
        help="set one declared hosting secret through a hidden prompt")
    host_p.add_argument("--generate", dest="generate_secrets", action="store_true",
        help="generate any declared generated secrets that are missing")
    host_login_lifetime = host_p.add_mutually_exclusive_group()
    host_login_lifetime.add_argument("--ttl-seconds", type=int, default=None,
        help="one-time login URL lifetime (60-3600 seconds; manifest default when omitted)")
    host_login_lifetime.add_argument("--permanent", action="store_true",
        help="host login-url: reusable native WordPress link without expiry; replaces the previous link")
    host_p.add_argument("--service", default=None, metavar="ENTRY",
        help="host login-url: declared autologin entry to issue a link for; host exec: deployed Compose service to run in; "
             "host logs: read only this service")
    from sandbox.hosting.host_exec_options import add_stdin_arguments
    add_stdin_arguments(host_p, "host exec")
    host_p.add_argument("--email", default=None,
        help="host login-url: sign in as this address for this link only")
    host_p.add_argument("--save-email", action="store_true",
        help="host login-url: also make --email this target's saved default")
    host_p.add_argument("--uses", type=int, default=None, metavar="N",
        help="host login-url (site_gate): sessions one share link may start (1-20, default 1); "
             "host share create: browsers that may open the link (1-20, default no limit)")
    host_p.add_argument("--list", dest="list_links", action="store_true",
        help="host login-url (site_gate): list live share links and sessions (ids only)")
    host_p.add_argument("--revoke", default=None, metavar="ID|all",
        help="host login-url (site_gate): revoke a share link (l-...) with its sessions, a session (s-...), or all")
    host_p.add_argument("--lines", "--tail", dest="lines", type=int, default=200,
        help="bounded number of recent hosted-service log lines (1-1000; --tail is an alias)")
    host_p.add_argument("--apply-log", action="store_true",
        help="read the protected replayable host-apply log instead of service logs")
    host_p.add_argument("--initializer", default=None, metavar="SERVICE",
        help="with diagnose, read-only proof for one declared compose.init_services entry")
    host_p.add_argument("--request-id", default=None,
        help="replay-safe request identity, 1 to 64 letters, digits, . _ : or -")
    host_p.add_argument("--verified-plan", default=None, metavar="PATH",
        help="closed VerifiedImagePlan v1 or VerifiedImagePlanSet v2 JSON for host stage")
    host_p.add_argument("--machine-plan-set-policy", default=None, metavar="PATH",
        help="closed machine-owned v2 multi-image policy for `host image verify`")
    host_p.add_argument("--provision-phase", choices=[
        "machine-policy", "stage-bundle", "activation-bundle"], default=None,
        help="dependency-ordered v2 first-activation artifact to prepare")
    host_p.add_argument("--policy-authority-id", default=None)
    host_p.add_argument("--policy-revision", type=int, default=None)
    host_p.add_argument("--service-image-binding", action="append", default=None,
        metavar="SERVICE=database|queue|web|worker")
    host_p.add_argument("--activation-environment-binding", action="append", default=None,
        metavar="database|queue|web|worker=ENVIRONMENT_VARIABLE")
    host_p.add_argument("--credential-source-reference", default=None,
        metavar="SOURCE/KEY")
    host_p.add_argument("--credential-expires-at", default=None, metavar="RFC3339")
    host_p.add_argument("--use-installed-authority", action="store_true",
        help="reuse the exact target-installed rollback authority for machine policy")
    host_p.add_argument("--rollback-public-key", default=None, metavar="PATH")
    host_p.add_argument("--rollback-authority-id", default=None)
    host_p.add_argument("--rollback-authority-revision", default=None)
    host_p.add_argument("--compose-provider-revision", default=None)
    host_p.add_argument("--snapshot-expires-at", type=int, default=None)
    host_p.add_argument("--candidate-input-contract", choices=["candidate-v1", "candidate-v2"],
        default="candidate-v1",
        help="explicit activation-bundle private input contract; candidate-v2 prepares stopped-container secret files")
    host_p.add_argument("--grant-ttl-seconds", type=int, default=900)
    host_p.add_argument("--signed-receipt-directory", default=None, metavar="PATH",
        help="closed receipt, payload, and offline Sigstore bundle directory")
    host_p.add_argument("--staged-proof", default=None, metavar="PATH",
        help="closed retained Feature 050 StagedImageProof JSON claim for host image actions")
    host_p.add_argument("--admission-deadline", default=None, metavar="RFC3339",
        help="finite proof-custody admission deadline for a new image activation acceptance")
    host_p.add_argument("--activation-transaction", default=None, metavar="DIGEST",
        help="exact active transaction digest for `host image recover`")
    host_p.add_argument("--settlement-phase", default=None,
        choices=["observe", "plan", "containment-plan", "containment-apply", "sign-approval", "sign-forward-approval", "install-approval", "install-forward-approval", "apply"],
        help="separate incident review, installed approval, and settlement phases")
    host_p.add_argument("--settlement-plan", default=None, metavar="PATH")
    host_p.add_argument("--settlement-data-assessment", default=None, metavar="PATH")
    host_p.add_argument("--settlement-approval", default=None, metavar="DIGEST")
    host_p.add_argument("--approval-file", default=None, metavar="PATH")
    host_p.add_argument("--approval-public-key", default=None, metavar="PATH")
    host_p.add_argument("--settlement-forward-approval", default=None, metavar="DIGEST",
        help="installed separate approval for this exact successor activation")
    host_p.add_argument("--forward-review", default=None, metavar="PATH")
    host_p.add_argument("--settlement-predecessor", default=None, metavar="DIGEST",
        help="exact terminal settlement receipt for the successor activation")
    host_p.add_argument("--stage-status", action="store_true",
        help="read the exact Feature 050 request status without helper or credential access; without --verified-plan, look the request up by --request-id")
    host_p.add_argument("--reconcile", action="store_true",
        help="with confirmed host stage, close only a fully proven v2 cleanup uncertainty")
    host_p.add_argument("--job-id", default=None,
        help="failed durable host-apply job identity for recovery")
    host_p.add_argument("--reallocate-loopback-port", type=int, default=None, metavar="OLD",
        help="apply only: replace a proven conflicting failed-target allocation; requires original request and generation")
    host_p.add_argument("--original-request-id", default=None,
        help="original failed host-apply request identity")
    host_p.add_argument("--expected-generation", type=int, default=None,
        help="exact hosting generation fence for recovery")
    host_p.add_argument("--continue-edge", action="store_true",
        help="continue only the proven pending edge after a successful observation")
    host_p.add_argument("--observation-request-id", default=None,
        help="successful observation request referenced by edge continuation")
    host_p.add_argument("--evidence-id", default=None,
        help="exact observation evidence digest referenced by edge continuation")
    host_p.add_argument("--include", action="append", default=None, metavar="PATH",
        help="explicit relative source path to include (repeatable; credential-like paths are refused)")
    host_p.add_argument("--watch", action="store_true",
        help="keep polling and transfer changed source generations without restarting Compose")
    host_p.add_argument("--watch-seconds", type=int, default=3600,
        help="maximum watch duration in seconds (1-86400; default 3600)")
    host_p.add_argument("--interval", type=float, default=0.25,
        help="watch polling interval in seconds (0.1-10; default 0.25)")
    host_p.add_argument("--debounce", type=float, default=0.5,
        help="minimum quiet window after a transfer in watch mode (0.1-10; default 0.5)")
    host_p.add_argument("--json", action="store_true", help="print JSON")
    host_p.add_argument("--credential-scope", choices=("personal-local",), default=None,
        help="explicitly use this controller's existing credential workflow")
    host_p.add_argument('--exec-capture-artifacts', action='store_true', help=argparse.SUPPRESS)


    preview_p = sub.add_parser("preview", help="Create and remove disposable public remote Sandbox instances")
    preview_p.add_argument("action", choices=["create", "list", "destroy", "cleanup"])
    preview_p.add_argument("--remote", default=None, help="registered provisioned remote")
    preview_p.add_argument("--project-dir", default=None, help="project to deploy (default: current directory)")
    preview_p.add_argument("--name", default=None, help="optional stable preview name")
    preview_p.add_argument("--id", default=None, help="preview id for destroy")
    preview_p.add_argument("--base-domain", default=None,
        help="Cloudflare-managed preview domain suffix (default: hosting.public_base_domain)")
    preview_p.add_argument("--ttl-hours", type=int, default=24, help="expiry for a created preview (default: 24)")
    preview_p.add_argument("--confirm", action="store_true", help="allow remote, DNS, and container mutation")
    preview_p.add_argument("--request-id", default=None,
        help="stable creation delivery request identity")
    preview_p.add_argument("--verify-timeout", type=int, choices=range(10, 301),
        metavar="10..300", default=None, help="aggregate public verification deadline in seconds")
    preview_p.add_argument("--json", action="store_true", help="print JSON")

    hermes_p = sub.add_parser("hermes", help="Install and operate Hermes Agent on a configured remote")
    hermes_p.add_argument("action", choices=["install", "setup", "doctor", "status", "provider", "chat", "skills", "run", "job", "cron", "repo", "gateway", "worktree", "update", "backup", "cleanup", "policy", "agent", "health", "acceptance", "dashboard", "dashboard-ui", "state", "drive", "authorization"],
        help="core action, or repo/gateway/dashboard subcommand group")
    hermes_p.add_argument("subaction", nargs="?", default=None,
        help="provider: openrouter; chat: status; skills: status|enable-sandbox; dashboard: status|install|setup|start|stop|restart|doctor|logs|exposure-status|adopt|expose|unexpose|basic-auth; repo: auth|clone|list|sync; job: status|kill; cron: list|output|validate|create|route|run|catalog|reconcile|verify; gateway: setup|install|start|stop|restart|status|logs|converge; worktree: list|inspect|preserve; update: plan|provenance|apply; backup: create|list|restore; policy: show|set; agent: max-turns; acceptance: v2; dashboard-ui: install|status|upgrade|uninstall|catalog; state: setup|sync|restore; drive: setup|backup|list|restore; authorization: sync|list|show|request|approve")
    hermes_p.add_argument("target", nargs="?", default=None,
        help="repo auth provider, or an optional subcommand target")
    hermes_p.add_argument("--remote", required=True, help="configured remote name")
    hermes_p.add_argument("--version", default=None, help="immutable Hermes release tag")
    hermes_p.add_argument("--commit", default=None, help="full commit expected for --version")
    hermes_p.add_argument("--repo", default=None, help="managed repository name")
    hermes_p.add_argument("--url", default=None, help="repository URL for `hermes repo clone`")
    hermes_p.add_argument("--state-repo", default=None, help="private GitHub state repository URL for `hermes state setup`")
    hermes_p.add_argument("--drive-destination", default=None, help="rclone Drive destination for `hermes drive setup`, e.g. gdrive:hermes-backups")
    hermes_p.add_argument("--passphrase-stdin", action="store_true", help="read a Drive recovery passphrase from standard input")
    hermes_p.add_argument("--token-stdin", action="store_true",
        help="read a fine-grained GitHub repository token from stdin for `repo auth github`")
    hermes_p.add_argument("--name", default=None, help="managed repository name for clone")
    hermes_p.add_argument("--job", default=None, help="catalog-managed Hermes job name for authorization")
    hermes_p.add_argument("--ref", default=None, help="branch, tag, or ref to clone")
    hermes_p.add_argument("--prompt", default=None, help="one-shot Hermes prompt")
    hermes_p.add_argument("--schedule", default=None, help="Hermes cron expression or interval")
    hermes_p.add_argument("--workdir", default=None,
        help="absolute remote working directory for a cron job or one-shot run")
    hermes_p.add_argument("--profile", choices=["luna", "terra", "sol"], default="terra",
        help="validated Sandbox route for a cron job (default: terra)")
    hermes_p.add_argument("--no-worktree", action="store_true", help="run against the primary checkout")
    hermes_p.add_argument("--scope", default=None, help="bounded authorization scope slug")
    hermes_p.add_argument("--replay-origin", default=None, help="exact HTTPS origin approved for replay")
    hermes_p.add_argument("--authorization-catalog", default=None,
        help="path to a standalone dashboard authorization catalog")
    hermes_p.add_argument("--reason", default=None, help="non-secret authorization rationale")
    hermes_p.add_argument("--expires-in-minutes", type=int, default=1440, help="authorization request expiry (1-1440)")
    hermes_p.add_argument("--async", dest="run_async", action="store_true", help="return a detached job id")
    hermes_p.add_argument("--yolo", action="store_true",
        help="bypass Hermes dangerous-command approvals for this one-shot run")
    hermes_p.add_argument("--timeout", type=int, default=1200, help="one-shot timeout in seconds")
    hermes_p.add_argument("--allow", dest="allowlist", action="append", default=None,
        help="explicit gateway allowlist entry (repeatable)")
    hermes_p.add_argument("--lines", type=int, default=200, help="maximum gateway log lines")
    hermes_p.add_argument("--confirm", action="store_true", help="confirm a protected Hermes operation")
    hermes_p.add_argument("--force-replace", action="store_true", help="replace every observed cron entry from the committed catalog")
    hermes_p.add_argument("--port", type=int, default=None, help="loopback dashboard port (default 9119)")
    hermes_p.add_argument("--fqdn", default=None, help="public dashboard hostname for expose")
    hermes_p.add_argument("--plan", action="store_true", help="show a read-only dashboard exposure plan")
    hermes_p.add_argument("--basic-auth-user", default=None, help="optional dashboard Basic Auth username")
    hermes_p.add_argument("--basic-auth-secret", default=None, help="approved secret reference for dashboard Basic Auth")
    hermes_p.add_argument("--backup-id", default=None, help="backup identifier for a protected restore")
    hermes_p.add_argument("--dry-run", action="store_true", help="show Hermes cleanup candidates without removing them")
    hermes_p.add_argument("--resolve-stale", action="store_true",
        help="with `hermes cleanup --confirm`, acknowledge provably dead sessions without deleting worktrees")
    hermes_p.add_argument("--max-jobs", type=int, default=None, help="maximum concurrent Hermes jobs")
    hermes_p.add_argument("--max-turns", default=None,
        help="Hermes tool-call turn limit: a positive integer or unlimited")
    hermes_p.add_argument("--max-worktrees", type=int, default=None, help="maximum active Hermes worktrees")
    hermes_p.add_argument("--min-free-disk-mb", type=int, default=None, help="minimum free disk before launching Hermes")
    hermes_p.add_argument("--min-free-memory-mb", type=int, default=None, help="minimum free memory before launching Hermes")
    hermes_p.add_argument("--job-id", default=None, help="Hermes detached job identifier")
    hermes_p.add_argument("--offset", type=int, default=0, help="byte offset for incremental Hermes job output")
    hermes_p.add_argument("--json", action="store_true", help="print a stable JSON envelope")

    en = sub.add_parser("ensure",
        help="Boot the instance for a project dir (create-if-missing); per-project / MCP-first")
    en.add_argument("--project-dir", dest="project_dir", default=None,
        help="project directory (default: current directory)")
    en.add_argument("--config-file", dest="config_file", default=None,
        help="project-relative path to an explicit sandbox.config.json/yml/yaml; "
             "requires --project-dir")
    en.add_argument("--json", action="store_true",
        help="print the instance record as JSON (for the MCP server)")
    en.add_argument("--label", default=argparse.SUPPRESS,
        help="target an ADDITIONAL instance for this project root "
             "(multi-instance-per-root), e.g. 'qa' or 'php81'; default: the "
             "project's default instance. Minting a brand-new label needs --create.")
    en.add_argument("--create", action="store_true",
        help="deliberately mint a new instance for --label if one doesn't "
             "exist yet (guards against typo-spawning an extra stack)")
    en.add_argument("--runtime", choices=("docker", "rexenv"), default=None,
        help="explicit runtime for creating a WordPress instance (docker or rexenv)")
    en.add_argument("--reveal-login", dest="reveal_login", action="store_true",
        help="emit the usable autologin login_url in --json output instead of "
             "the redacted placeholder (local loopback instances, or the "
             "instance on the selected --remote)")
    ensure_target = en.add_mutually_exclusive_group()
    ensure_target.add_argument("--local", action="store_true", help="force local execution")
    ensure_target.add_argument("--remote", help="ensure on a provisioned remote")
    en.add_argument("--workspace", dest="workspace", help="remote reusable workspace label")
    en.add_argument("--creation-context-json", default=None,
        help="closed nonsecret creation context bound to the original request")
    en.add_argument("--expected-incarnation", default=None,
        help="refuse if the selected instance incarnation differs")
    creation_mode = en.add_mutually_exclusive_group()
    creation_mode.add_argument("--creation-capability", action="store_true",
        help="read controller creation capability without creating an instance")
    creation_mode.add_argument("--creation-receipt", action="store_true",
        help="read the original creation receipt without replaying ensure")
    creation_mode.add_argument("--creation-prepare-json", default=None,
        help="prepare bounded nonsecret creation intent without effects")
    creation_mode.add_argument("--creation-url-json", default=None,
        help="mutate home/siteurl under the original creation context and exact incarnation")
    en.add_argument("--creation-kind", choices=("wordpress", "compose"), default=None,
        help="runtime kind for a controller-only creation capability query")
    en.add_argument("--creation-runtime-mode", choices=("compose", "owned-native"), default=None,
        help="runtime mode for a controller-only creation capability query")

    ins = sub.add_parser("instance",
        help="Suspend/resume or delete a sandbox instance")
    ins.add_argument(
        "action", choices=["list", "suspend", "resume", "delete"],
        help="list all instances, or change one named instance's lifecycle",
    )
    ins.add_argument("name", nargs="?", help="instance name (not needed for list)")
    ins.add_argument('--creation-context-json', default=None,
        help='original creation context required for conditional delete')
    ins.add_argument('--expected-incarnation', default=None,
        help='delete only the exact originally created incarnation')
    ins.add_argument("--yes", action="store_true",
        help="skip the confirmation prompt on delete")
    ins.add_argument("--dry-run", action="store_true",
        help="delete: preview what would be removed and change nothing")
    ins.add_argument("--project-dir", default=None,
        help="filter list to instances owned by this project root")
    ins.add_argument("--json", action="store_true",
        help="print a machine-readable inventory when action is list")
    instance_target = ins.add_mutually_exclusive_group()
    instance_target.add_argument(
        "--local", action="store_true",
        help="operate on an instance on this machine (the default)",
    )
    instance_target.add_argument(
        "--remote", metavar="NAME",
        help="operate on one exact instance name on a registered remote; "
             "currently supported for delete",
    )

    sec = sub.add_parser("secure",
        help="Upgrade an instance to trusted https://<name>.tst (opt-in)")
    sec.add_argument("name", nargs="?",
        help="instance to secure (default: the targeted/main instance)")



    ob = sub.add_parser("onboard",
        help="Guided setup for an existing instance (plugins, https, focus)")
    ob.add_argument("--plugin", dest="plugins", action="append", default=None,
        help="wp.org plugin slug to install (repeatable)")
    ob.add_argument("--seed", default=None, help="WXR file in runtime/seeds/")
    ob.add_argument("--theme", default=None, help="theme slug to activate")
    ob.add_argument("--wp-debug", dest="wp_debug", action="store_true",
        help="enable WP_DEBUG")
    ob.add_argument("--minimal", action="store_true",
        help="skip prompts (non-interactive)")
    ob.add_argument("--site-title", dest="site_title", default=None)

    gl = sub.add_parser("global",
        help="Install a global `sb` command so you can run it from any folder")
    gl.add_argument("--remove", action="store_true",
        help="remove the global `sb` symlink instead of installing it")
    gl.add_argument("--node-ca", action="store_true",
        help="set NODE_EXTRA_CA_CERTS globally for local mkcert/Herd HTTPS")

    un = sub.add_parser("uninstall",
        help="Remove the whole sandbox (containers, volumes, proxy, MCP)")
    un.add_argument("--yes", action="store_true", help="skip confirmation")
    un.add_argument("--purge", action="store_true",
        help="also remove the install directory")

    ca = sub.add_parser("cache",
        help="Inspect or clear the shared plugin/theme/core download cache")
    ca.add_argument("action", nargs="?", choices=["info", "clear"], default="info",
        help="info (default) shows size/counts; clear empties it")
    ca.add_argument("layer", nargs="?", choices=["wp-cli", "wp-http"],
        help="limit `clear` to one layer (default: both)")
    ca.add_argument("--yes", action="store_true",
        help="skip the confirmation prompt on `clear`")

    lic = sub.add_parser("license",
        help="Manage Elementor Pro licensing")
    lic.add_argument("action", nargs="?",
        choices=["status", "set", "clear", "elementor-sync", "sync"],
        default="status",
        help="status (default, masked); set <family> <key>; clear [family]; "
             "elementor-sync (share a connected Elementor Pro activation across instances)")
    lic.add_argument("family", nargs="?", choices=["elementor"],
        help="license family for set/clear (clear without it clears all). "
    )
    lic.add_argument("key", nargs="?",
        help="the license key for `set` (stored in the gitignored secret store; never echoed)")
    lic.add_argument("--from", dest="from_instance", default=None,
        help="for elementor-sync: the instance you connected Elementor Pro on "
             "(default: auto-detect the connected instance)")
    lic.add_argument("--json", action="store_true",
        help="emit a redacted JSON document (status only)")

    px = sub.add_parser("pxdiff",
        help="Pixel-diff two PNG screenshots (reference vs build) + locate the drift")
    px.add_argument("reference", help="reference PNG path")
    px.add_argument("build", help="build/screenshot PNG path")
    px.add_argument("--diff-out", dest="diff_out", default=None,
        help="write the red-overlay diff PNG here (e.g. tmp/diff.png)")
    px.add_argument("--threshold", type=float, default=0.1,
        help="pixelmatch colour sensitivity 0..1 (default 0.1)")
    px.add_argument("--bands", type=int, default=12,
        help="horizontal slices for the per-band locator (default 12)")
    px.add_argument("--json", action="store_true", help="emit raw JSON instead of a summary")

    vr = sub.add_parser("vrdiff",
        help="BackstopJS visual-regression diff (reference URL vs build URL) + browsable HTML web report")
    vr.add_argument("reference_url", help="reference design URL (captured first)")
    vr.add_argument("build_url", help="build URL to compare against the reference")
    vr.add_argument("--label", default="page", help="scenario label shown in the report (default: page)")
    vr.add_argument("--viewport", action="append", metavar="WxH",
        help="viewport WxH, repeatable for responsive checks (default: 1280x900)")
    vr.add_argument("--selector", default="document",
        help="capture selector; 'document' = full page (default)")
    vr.add_argument("--threshold", type=float, default=0.1,
        help="mismatch tolerance 0..1 (default 0.1)")
    vr.add_argument("--delay", type=int, default=1500,
        help="ms to wait after load before capture, lets fonts/images settle (default 1500)")
    vr.add_argument("--workdir", default="tmp/vrdiff",
        help="where to write bitmaps + the HTML report (default tmp/vrdiff)")
    vr.add_argument("--no-open", dest="no_open", action="store_true",
        help="don't auto-open the HTML report in a browser")
    vr.add_argument("--json", action="store_true", help="emit raw JSON instead of a summary")

    se = sub.add_parser("specextract",
        help="Run extract-web.js on a URL → DesignSpec v1 JSON (Phase 1 extraction, scripted)")
    se.add_argument("url", help="URL to extract (reference design or the build page)")
    se.add_argument("--out", default="-", help="write DesignSpec JSON here (default: stdout)")
    se.add_argument("--root", default=None,
        help="override the content-root selector (e.g. .elementor, .eb-fullwidth-content-wrapper)")
    se.add_argument("--extractor", default=None, help="extractor JS path (default: the skill's extract-web.js)")
    se.add_argument("--width", type=int, default=1280, help="viewport width — MUST match ref/build (default 1280)")
    se.add_argument("--height", type=int, default=900, help="viewport height (default 900)")
    se.add_argument("--dwell", type=int, default=450, help="ms dwell per scroll step so lazy media loads (default 450)")
    se.add_argument("--settle", type=int, default=30, help="max seconds to wait for image downloads to complete (default 30)")
    se.add_argument("--no-freeze", dest="no_freeze", action="store_true",
        help="do NOT pause CSS animation/transition/media before measuring")
    se.add_argument("--timeout", type=int, default=30, help="navigation timeout seconds (default 30)")
    se.add_argument("--login", action="store_true", help="log in via wp-login.php before navigating")
    se.add_argument("--auto-login", dest="auto_login", action="store_true", help="log in only when the URL is /wp-admin/")
    se.add_argument("--login-user", dest="login_user", default="", help="WP username (else $WP_ADMIN_USER or admin)")
    se.add_argument("--login-password", dest="login_password", default="", help="WP password (else $WP_ADMIN_PASSWORD)")

    sd = sub.add_parser("specdiff",
        help="DesignSpec v1 diff (reference vs build JSON) — Phase 3 ranked defect report")
    sd.add_argument("reference", help="reference DesignSpec JSON path (extract-web.js on the reference)")
    sd.add_argument("build", help="build DesignSpec JSON path (extract-web.js on the build)")
    sd.add_argument("--json", action="store_true", help="emit raw JSON instead of a summary")

    sg = sub.add_parser("specgate",
        help="DesignSpec v1 done-gate (reference vs build JSON) — Phase 5 numeric PASS/FAIL")
    sg.add_argument("reference", help="reference DesignSpec JSON path")
    sg.add_argument("build", help="build DesignSpec JSON path")
    sg.add_argument("--json", action="store_true", help="emit raw JSON instead of a summary")

    # Feature-owned commands are composed here. Existing parser definitions
    # above are the explicit compatibility bridge and are never duplicated.
    compose_missing_parsers(sub, COMMAND_SPECS.specs())

    # Global --instance flag accepted both BEFORE and AFTER the subcommand.
    # argparse can't natively share a global flag with all subparsers, so
    # we register it on the top-level parser AND inject the same flag onto
    # every subparser. Default is None so we can distinguish "user chose an
    # instance" from "user didn't say"; resolved below.
    p.add_argument("--instance", default=None,
        help="Which sandbox instance to target (default: $SANDBOX_INSTANCE, "
             "else the instance registered for the current project dir; "
             "errors if neither resolves)")
    # Global --label: sibling to --instance, for multi-instance-per-root — pick
    # WHICH of the cwd project's instances to target when it owns more than
    # one. Ignored when --instance (a globally-unique name) is also given.
    p.add_argument("--label", default=None,
        help="Which of the cwd project's instances to target, when it owns "
             "more than one (multi-instance-per-root), e.g. 'qa'. Ignored if "
             "--instance is also given. Default: the project's sole/default "
             "instance.")
    for sp_name, sp_parser in (sub.choices or {}).items():
        # Don't double-add when a subparser already has --instance/--label
        # (en/ap/vr define their own --label with different semantics).
        if not any(a.option_strings == ["--instance"]
                   for a in sp_parser._actions):
            # default=SUPPRESS so that when --instance is NOT passed after the
            # subcommand, the subparser doesn't clobber a value the top-level
            # parser already set from a BEFORE-subcommand --instance. Without
            # this, `./sb --instance xx focus` silently resolved to main.
            instance_help = None
            if sp_name == "ensure":
                instance_help = (
                    "invalid for ensure; use --project-dir/--label and --create "
                    "for a new label.\n"
                    "Use sb apply --instance NAME for an existing named instance"
                )
            elif sp_name == "init":
                instance_help = (
                    "invalid for init; use --project-dir to select the project; "
                    "use sb ensure --label for an additional instance"
                )
            sp_parser.add_argument("--instance", default=argparse.SUPPRESS,
                                   help=instance_help)
        if not any(a.option_strings == ["--label"] for a in sp_parser._actions):
            sp_parser.add_argument("--label", default=argparse.SUPPRESS)

    from sandbox.application.command_selection import bind_cli_command_parser, host_positionals_first
    bind_cli_command_parser(p, _selection_argv)
    normalized_argv = _normalize_test_routing_options(list(sys.argv[1:]))
    raw_argv = _consume_strict_runtime(normalized_argv)
    from sandbox.remote_runtime.verdict import strict_requested
    forwarded_argv = _forwarded_cli_argv(normalized_argv, strict=strict_requested())
    from sandbox import cli_help
    if _PARTLY_LOADED:
        _parse_partly_loaded(p, raw_argv)
    concise_help = cli_help.leaf_help(p, raw_argv)
    if concise_help is not None:
        sys.stdout.write(concise_help)
        sys.exit(0)
    raw_argv = cli_help.expand_help_all(raw_argv)
    head_argv, host_exec_argv = raw_argv, None
    if "host" in raw_argv and "--" in raw_argv:
        from sandbox.hosting.host_exec import split_passthrough
        head_argv, host_exec_argv = split_passthrough(raw_argv)
    args = p.parse_args(host_positionals_first(p, head_argv))
    if host_exec_argv is not None:
        if getattr(args, "cmd", None) == "host" and getattr(args, "action", None) == "exec":
            args.exec_argv = host_exec_argv
        else:
            args = p.parse_args(host_positionals_first(p, raw_argv))
    args._server_cli_argv = forwarded_argv
    if getattr(args, "cmd", None) == "host" and getattr(args, "action", None) == "share":
        # `host share revoke ID|all` reuses the optional positional slot.
        args.share_id, args.tailnet_hostname = args.tailnet_hostname, None
    if getattr(args, "cmd", None) == "host" and getattr(args, "action", None) != "tailnet-name":
        # Spec 078 added an optional FQDN positional and three sub-actions;
        # every other host action keeps refusing them as argparse did.
        if getattr(args, "tailnet_hostname", None) is not None:
            host_p.error(f"unrecognized arguments: {args.tailnet_hostname} "
                         "(a hostname argument is only accepted by `host tailnet-name`)")
        if (getattr(args, "image_action", None) in {"add", "renew", "remove"}
                and not (args.action == "follow" and args.image_action != "renew")):
            host_p.error(f"{args.image_action} is only available with `host tailnet-name`")
        if (getattr(args, "image_action", None) in {"pause", "resume", "run-now", "kick", "key", "tick", "apply",
                                                    "status-direct"}
                and args.action != "follow"):
            host_p.error(f"{args.image_action} is only available with `host follow`")
        if getattr(args, "image_action", None) == "status-direct" and not getattr(args, "here", False):
            host_p.error("status-direct is internal; use `host follow status`")
        if getattr(args, "exec_without_input", False) and args.action != "exec":
            host_p.error("-n/--no-stdin is only available with `host exec`")
        if getattr(args, "exec_stdin_wait", None) is not None and args.action != "exec":
            host_p.error("--stdin-wait is only available with `host exec`")
        if getattr(args, "max_wait", None) is not None and args.image_action != "kick":
            host_p.error("--max-wait is only available with `host follow kick`")
        if getattr(args, "image_action", None) in {"create", "revoke"} and args.action != "share":
            host_p.error(f"{args.image_action} is only available with `host share`")
    if getattr(args, "mode", None) == _TEST_MODE_OMITTED_SENTINEL:
        args.mode = None
    pre_command_label = _global_label_before_subcommand(raw_argv)
    if pre_command_label is not None and args.cmd not in {"domains", "native", "vrdiff"}:
        args.label = pre_command_label
    if not args.cmd:
        p.print_help()
        return

    command_spec = COMMAND_SPECS.get(args.cmd)
    if args.cmd == 'delivery' and _explicit_global_option(raw_argv, '--instance'):
        die('delivery is scope-selected and does not accept --instance', 2)
    if (command_spec is not None and command_spec.preconfiguration_dispatch is not None
            and command_spec.preconfiguration_dispatch(args)):
        return

    if args.cmd == 'instance' and args.action == 'delete':
        # cmd_instance resolves, compares and deletes under the owner's project
        # writer lock. Do not regenerate runtime/config files before a
        # conditional mismatch refuses.
        from sandbox.commands.instances_cmd import cmd_instance
        args.resolved_instance = None
        cmd_instance(load_config(), args)
        return

    # Spec 072: before any command effect, fast-forward this controller to a
    # newer published revision a remote reported, then re-run once.
    from sandbox.controller_update.hook import maybe_auto_update
    maybe_auto_update(args, sys.argv)
    from sandbox.remote_runtime.stale_release import warn_if_stale_release
    warn_if_stale_release(ROOT, sys.stderr)

    if args.cmd == "client-update":
        from sandbox.controller_update.daily import run
        if args.action == "now" and release_checkout is not None:
            release_checkout()
        raise SystemExit(run(args.action, ROOT))

    # Feedback storage is independent of machine config and must remain usable
    # when sandbox.local.yml itself needs recovery.
    if args.cmd == "feedback":
        COMMANDS["feedback"]({}, args)
        return

    if getattr(args, "config_file", None) and not getattr(args, "project_dir", None):
        die("--config-file requires an explicit --project-dir", 2)

    if (args.cmd == "wp" and getattr(args, "remote", None)
            and _explicit_global_option(raw_argv, "--instance")):
        die(
            "wp with --remote is project-scoped and cannot combine --instance; "
            "use --project-dir and an exact --label.",
            2,
        )

    # A remote status/logs request has two deliberately separate target
    # domains. The outer remote form is dispatched directly to the remote
    # lifecycle adapter: it must not require a local sandbox config, registry
    # record, cwd-selected instance, capability, migration, or generated-file
    # write. On a project-root route an explicit --instance is still an inner
    # local selector and therefore has no meaning; reject it before any local
    # helper can run (including the automatic migration check below). A direct
    # remote-instance route uses that selector intentionally.
    outer_remote_observation, inner_local_observation = _project_observation_route(args)
    if (
        outer_remote_observation
        and getattr(args, "project_dir", None)
        and _explicit_global_option(raw_argv, "--instance")
    ):
        die(
            f"{args.cmd} with --remote and --project-dir cannot combine --instance; "
            "omit --instance because the remote workspace resolves its inner "
            "instance, or use --local for a local project observation.",
            2,
        )

    if outer_remote_observation:
        # `cmd_status`/`cmd_logs` enter `_remote_lifecycle` before touching the
        # local instance.  Passing an empty config is intentional: the remote
        # target service loads the explicit project root itself, while the
        # local global config may not exist on a controller-only machine.
        args.resolved_instance = None
        try:
            COMMANDS[args.cmd]({}, args)
        except RemoteJobAdmissionError as exc:
            _dispatch_remote_admission_error(exc, args)
        except RemoteJobTransportError as exc:
            _dispatch_remote_transport_error(exc, args)
        return

    # `setup` prepares the whole registry and is deliberately not an
    # instance-routing command. Refuse selectors before migration, config
    # loading, preflight, or any runtime handler can cause side effects.
    if args.cmd == "setup" and (
        _explicit_global_option(raw_argv, "--instance")
        or _explicit_global_option(raw_argv, "--label")
    ):
        die(
            "setup is registry-wide; use `sb apply --instance NAME` or "
            "`sb ensure --project-dir DIR` for project-scoped setup.",
            2,
        )

    if args.cmd == "apply" and getattr(args, "project_dir", None) and _explicit_global_option(raw_argv, "--instance"):
        die(
            "apply accepts either --instance NAME or --project-dir DIR with "
            "--label LABEL; do not combine both selectors.",
            2,
        )

    # `init` is project-routed and derives its target from --project-dir and
    # --label. A shared global --instance selector was otherwise accepted but
    # ignored by the initializer, which could scaffold/boot the controller cwd
    # instead of the explicitly named fixture. Refuse it before migration,
    # config loading, or any runtime handler can mutate state.
    if args.cmd == "init" and _explicit_global_option(raw_argv, "--instance"):
        die(
            "init is project-scoped and cannot target --instance NAME; use "
            "`sb init --project-dir DIR` to select the project; use "
            "`sb ensure --project-dir DIR --label LABEL --create` for an "
            "additional instance.",
            2,
        )

    # ``ensure`` is project-routed and derives its target from
    # ``--project-dir``/``--label``.  A global ``--instance`` selector was
    # accepted by the shared parser but never consumed by the ensure handler,
    # so accepting it could boot a different project than the operator named.
    # Reject both parser placements before migration, config loading, or any
    # compose/environment/runtime handler can cause a side effect.
    if args.cmd == "ensure" and _explicit_global_option(raw_argv, "--instance"):
        message = (
            "ensure is project-scoped and cannot target --instance NAME; use "
            "`sb ensure --project-dir DIR` with `--label LABEL` (and "
            "`--create` for a new label), or `sb apply --instance NAME` for "
            "an existing named instance."
        )
        named = getattr(args, "instance", None)
        try:
            owner = _core().registry_find_instance(named) if named else None
        except Exception:  # noqa: BLE001 - the hint is best-effort; the refusal stands
            owner = None
        if isinstance(owner, dict) and owner.get("root"):
            retry = ["sb", "ensure", "--project-dir", str(owner["root"])]
            if owner.get("label") and owner.get("label") != "default":
                retry += ["--label", str(owner["label"])]
            message += f" For '{named}' run: {shlex.join(retry)}"
        die(message, 2)

    # Pure diagnostic transports return before all legacy compatibility writers
    # and instance selection; a missing local runtime/config is not an error.
    if args.cmd == "delivery":
        if _explicit_global_option(raw_argv, "--instance"):
            die("delivery uses project-scoped trace or operation selectors; --instance is unsupported", 2)
        from sandbox.commands.delivery import configure, cmd_delivery
        from sandbox.delivery.context import build_delivery_service
        from sandbox.delivery.trace_context import build_trace_service
        configure(delivery_service_factory=build_delivery_service, trace_service_factory=build_trace_service)
        cmd_delivery({}, args)
        return

    covered_creation = args.cmd in {"ensure", "apply"} and getattr(args, "creation_context_json", None) is not None
    if covered_creation:
        from sandbox.server_config.models import validate_creation_context
        try:
            raw_context = args.creation_context_json
            if len(raw_context.encode("utf-8")) > 8192:
                raise ValueError("creation_context_invalid")
            validate_creation_context(json.loads(raw_context))
        except (ValueError, TypeError, UnicodeError):
            if getattr(args, "json", False):
                print(json.dumps({"schema_version": 1, "ok": False, "error": {"code": "creation_context_invalid"}}))
                raise SystemExit(2)
            die("creation_context_invalid", 2)
    if args.cmd == "ensure":
        query_requested = bool(getattr(args, "creation_capability", False) or getattr(args, "creation_receipt", False) or getattr(args, "creation_prepare_json", None) is not None)
        if (getattr(args, "creation_kind", None) is not None or getattr(args, "creation_runtime_mode", None) is not None) and not getattr(args, "creation_capability", False):
            die("--creation-kind and --creation-runtime-mode require --creation-capability", 2)
        if getattr(args, "creation_url_json", None) is not None:
            if not covered_creation or not getattr(args, "expected_incarnation", None):
                die("--creation-url-json requires --creation-context-json and --expected-incarnation", 2)
            if getattr(args, "remote", None) or getattr(args, "workspace", None):
                die("creation URL mutation runs on the executing controller; use its supported transport", 2)
            try:
                raw_url_mutation = args.creation_url_json
                if len(raw_url_mutation.encode("utf-8")) > 4096:
                    raise ValueError("creation_url_invalid")
                url_mutation = json.loads(raw_url_mutation)
                if type(url_mutation) is not dict or set(url_mutation) != {"instance_id", "url"}:
                    raise ValueError("creation_url_invalid")
            except (ValueError, TypeError, UnicodeError):
                if getattr(args, "json", False):
                    print(json.dumps({"schema_version": 1, "ok": False, "error": {"code": "creation_url_invalid"}}))
                    raise SystemExit(2)
                die("creation_url_invalid", 2)
            # This is a mutation transport, not a query. The owner takes its
            # project lock and checks the exact receipt/incarnation before each
            # URL write and readback; the CLI must not run ensure first.
            from sandbox.commands.instances_cmd import cmd_creation_url
            cmd_creation_url({}, args)
            return
        if query_requested:
            if getattr(args, "remote", None) or getattr(args, "workspace", None):
                die("creation queries run on the executing controller; use its supported transport", 2)
            if getattr(args, "creation_capability", False) and covered_creation:
                die("--creation-capability cannot combine --creation-context-json", 2)
            from sandbox.commands.instances_cmd import cmd_creation_query
            cmd_creation_query({}, args)
            return

    # Spec 009 upgrade path: before a normal command can touch the legacy
    # fallback, move it once when the selected base is genuinely empty.  The
    # helper re-execs this exact command after staging the data; explicit
    # migration/home commands keep their own dry-run and relocation semantics.
    command_spec = COMMAND_SPECS.get(args.cmd)
    # Exact archive mode owns its complete run-local lifecycle. Skip the
    # compatibility writers below so merely invoking it cannot regenerate the
    # caller's global Compose or environment files before host preflight.
    archive_plugin_check = (
        args.cmd == "plugin-check" and bool(getattr(args, "archive", None))
    )
    # The desktop may select a fresh application directory. Merely opening
    # the panel must never move a legacy installation there or regenerate it.
    managed_web = args.cmd == "web" and getattr(args, "desktop_managed", False)
    predispatch_skip = covered_creation or archive_plugin_check or managed_web or (
        args.cmd == "wp" and (bool(getattr(args, "remote", None)) or bool(getattr(args, "stack", None)))
    ) or bool(
        command_spec is not None
        and command_spec.predispatch_policy is not None
        and command_spec.predispatch_policy(args)
    ) or inner_local_observation
    if args.cmd not in {"migrate", "home", "ensure"} and not predispatch_skip:
        from sandbox.commands.migrate import maybe_auto_migrate
        maybe_auto_migrate()

    # Resource status and plan own an end-to-end request budget.  The
    # executable captures this timestamp before importing the CLI so parser,
    # config, and dispatch startup consume the same budget as the provider.
    if args.cmd == "resources" and getattr(args, "action", None) in {"status", "plan"}:
        if getattr(args, "action", None) == "plan":
            requested_budget = (
                args.budget if getattr(args, "budget", None) is not None else 60
            )
        else:
            requested_budget = (
                args.budget if getattr(args, "budget", None) is not None
                else 10 if getattr(args, "fast", False)
                else 900 if getattr(args, "refresh", False)
                else 15
            )
        args._invocation_deadline_monotonic = (
            float(invocation_started_monotonic) + float(requested_budget)
        )

    cfg = load_config()

    # Resolve which instance this invocation targets. Precedence:
    #   1. explicit --instance   2. $SANDBOX_INSTANCE
    #   3. the registry instance for the cwd's project (scoped by --label/
    #      $SANDBOX_LABEL when given)   4. error
    # There is no implicit/global instance: `sb <cmd>` in a project dir targets
    # THAT project's instance; run outside any registered project (and not
    # project-routed) it aborts with guidance rather than targeting a fallback.
    explicit = getattr(args, "instance", None) or os.environ.get("SANDBOX_INSTANCE")
    cwd_label = getattr(args, "label", None) or os.environ.get("SANDBOX_LABEL")
    if args.cmd == "resources":
        # Resource monitoring is host-global (or explicitly --remote), never
        # instance-routed. Avoid the mutable registry lock and unrelated
        # instance resolution on this bounded global command path.
        instances = {}
        chosen = None
    else:
        instances = resolve_instances(cfg)
        # Generic adapters own their lifecycle records; they do not belong in
        # the WordPress-specific sandbox.local.yml instance map.
        for entry in _core().registry_all().values():
            if entry.get("kind") == "compose" and entry.get("instance"):
                instances.setdefault(entry["instance"], entry)
        project_routed_with_root = (
            bool(getattr(args, "project_dir", None))
            and args.cmd in {
                "init", "ensure", "test", "mcp", "smoke", "e2e", "ci",
                "plugin-check", "deploy", "wp", "exec", "sync",
            }
        )
        if (inner_local_observation or project_routed_with_root) and not explicit:
            # The controller may be running from a different checkout (the
            # normal case for a staged remote workspace).  Resolve the inner
            # instance from the explicit project root and its registry only;
            # `_cwd_instance()` would silently inspect the controller cwd.
            if inner_local_observation:
                try:
                    selected = resolve_registered_instance(
                        getattr(args, "project_dir", None), label=cwd_label,
                    )
                except Exception as exc:
                    die(str(exc), 2)
                chosen = selected.get("instance") if selected else None
            elif args.cmd == "wp" and getattr(args, "remote", None):
                chosen = None
            elif args.cmd == "exec" and not getattr(args, "in_instance", False) and (
                    getattr(args, "remote", None) or getattr(args, "local", False)
                    or getattr(args, "detach", False)):
                # Durable exec resolves its own target from the project root;
                # a remote instance lives in the remote registry, never the
                # local one, so requiring a local record here refused every
                # `exec --project-dir DIR --remote` after `ensure --remote`.
                chosen = None
            elif args.cmd in {"wp", "exec"}:
                try:
                    selected = resolve_registered_instance(
                        getattr(args, "project_dir", None), label=cwd_label,
                    )
                except Exception as exc:
                    die(str(exc), 2)
                if not selected:
                    die(
                        f"no sandbox instance for project directory "
                        f"{Path(getattr(args, 'project_dir', '')).expanduser().resolve()}; "
                        "run `sb ensure --project-dir DIR` to create one"
                        + ("; to run a host command without an instance, use "
                           "`sb job-start --local --project-dir DIR -- <argv>`"
                           if args.cmd == "exec" else "") + ".",
                        2,
                    )
                chosen = selected.get("instance")
            else:
                # Project-routed handlers own their target resolution.  Do not
                # consult the controller cwd or a global default just because
                # the command happens to have an instance-shaped parser field.
                chosen = None
        else:
            # An explicitly named instance (including an unknown name) keeps
            # its normal precedence.  Do not replace an unknown selector with
            # the project's default record.
            chosen = explicit or _cwd_instance(label=cwd_label)
    # Project-dir-routed commands derive their instance from the project root
    # (registry / ensure_instance), not this global gate.
    PROJECT_ROUTED = {"init", "ensure", "test", "mcp", "smoke", "e2e", "ci", "plugin-check", "deploy", "sync"}
    # `apply` reconciles a PROJECT. Without --project-dir it used to fall
    # through to the sandbox.yml setup alias even when the caller had named an
    # instance or was standing inside a project — so `apply --instance X`
    # silently re-applied the whole sandbox instead of reconciling X. Infer the
    # project the caller clearly meant, and say which one was chosen.
    if args.cmd == "apply" and not getattr(args, "project_dir", None):
        implied, implied_label, source = _implied_project_target(explicit, cwd_label)
        if implied:
            requested_label = _explicit_global_label(raw_argv)
            if explicit and requested_label and requested_label != implied_label:
                die(
                    f"instance '{explicit}' is registered as label '{implied_label}', "
                    f"not '{requested_label}'; omit --label or use the matching label.",
                    2,
                )
            args.project_dir = implied
            args.label = implied_label
            if not getattr(args, "json", False):
                info(f"apply: reconciling the project at {implied} ({source}). "
                     f"label '{implied_label}'. Run `./sb setup` for the whole sandbox instead.")
    if args.cmd == "apply" and covered_creation and not getattr(args, "project_dir", None):
        die("creation context requires a resolved project; use --project-dir", 2)
    # `apply --project-dir` is project-routed (reconcile); bare `apply` is the
    # sandbox.yml setup alias.
    if args.cmd == "apply" and getattr(args, "project_dir", None):
        PROJECT_ROUTED = PROJECT_ROUTED | {"apply"}
    if args.cmd in {"status", "logs"} and getattr(args, "project_dir", None):
        PROJECT_ROUTED = PROJECT_ROUTED | {args.cmd}
    if args.cmd in {"wp", "exec"} and getattr(args, "project_dir", None):
        PROJECT_ROUTED = PROJECT_ROUTED | {args.cmd}
    if args.cmd == "wp" and (getattr(args, "remote", None) or getattr(args, "stack", None)):
        PROJECT_ROUTED = PROJECT_ROUTED | {"wp"}

    # Instance-scoped commands operate on ONE instance and require resolution.
    # Everything else is registry-wide/global (instances, dashboard, web, setup,
    # global, uninstall, domains, …) or takes its own name/project arg, so an
    # unresolved instance is fine for them.
    INSTANCE_SCOPED = {
        "up", "down", "status", "logs", "shell", "install", "wp", "seed",
        "doctor", "clean", "snapshot", "restore", "snapshots", "update", "open",
        "xdebug", "introspect", "secure", "server", "focus", "claude", "onboard",
        "abilities", "job", "jobs", "dump", "qm", "reset", "exec",
    }

    # An explicitly supplied instance label is intent, not a hint.  Resolve it
    # against the canonical project registry before dispatch so a typo cannot
    # silently fall back to ``default`` (or another label).  Remote workspace
    # labels and the domain/native/vrdiff semantic labels are separate
    # contracts, and ``ensure --create`` is the one deliberate minting path.
    explicit_label = _explicit_global_label(raw_argv)
    label_routed = args.cmd in INSTANCE_SCOPED or args.cmd in PROJECT_ROUTED
    semantic_label_command = args.cmd in {"domains", "native", "vrdiff"}
    explicit_instance = bool(getattr(args, "instance", None))
    remote_target = bool(getattr(args, "remote", None))
    allow_label_creation = args.cmd == "ensure" and bool(getattr(args, "create", False))
    if (
        explicit_label is not None
        and label_routed
        and not semantic_label_command
        and not explicit_instance
        and not remote_target
        and not allow_label_creation
        and not inner_local_observation
    ):
        label_project_dir = getattr(args, "project_dir", None) or Path.cwd()
        try:
            label_root = str(_core().find_project_root(label_project_dir))
        except Exception:
            label_root = None
        if label_root is not None:
            labels = _core().registry_list_for_root(label_root)
            if not any(item.get("label") == explicit_label for item in labels):
                known = ", ".join(str(item.get("label")) for item in labels) or "none"
                die(
                    f"label_not_found: no instance labelled '{explicit_label}' for "
                    f"{label_root} (existing labels: {known})",
                    2,
                )
    direct_instance_exec = args.cmd == "exec" and bool(getattr(args, "in_instance", False))
    durable_exec = args.cmd == "exec" and bool(
        getattr(args, "local", False) or getattr(args, "remote", None) or getattr(args, "detach", False)
    )
    remote_wp = args.cmd == "wp" and (bool(getattr(args, "remote", None)) or bool(getattr(args, "stack", None)))
    # Spec 082: a remote-only controller may have no local instance at all;
    # its doctor reports the mode and the remote targets instead.
    remote_only_doctor = (args.cmd == "doctor"
                          and local_runtime_remote_only())
    if chosen is None:
        if inner_local_observation:
            project_root = Path(getattr(args, "project_dir", "")).expanduser().resolve()
            label_hint = f" with label '{cwd_label}'" if cwd_label else ""
            die(
                f"no sandbox instance for project directory {project_root}{label_hint}; "
                "run `sb ensure --project-dir DIR` to create one.",
                2,
            )
        if (args.cmd in INSTANCE_SCOPED and not durable_exec and
                not direct_instance_exec and not remote_wp
                and not remote_only_doctor):
            # Distinguish "no instance at all for this cwd" from "cwd's
            # project owns MULTIPLE instances and neither --label nor a
            # default disambiguates" (multi-instance-per-root) — the latter
            # needs a --label hint, not "go run sb init".
            sc = _core()
            try:
                cwd_root = str(sc.find_project_root(Path.cwd()))
                owned = sc.registry_list_for_root(cwd_root)
            except Exception:
                owned = []
            if len(owned) > 1:
                labels = ", ".join(e["label"] for e in owned)
                _die_status_resolution(
                    args,
                    "instance_context_ambiguous",
                    f"project has {len(owned)} instances ({labels});",
                    "pass --label to select one.",
                )
            _known = ", ".join(sorted(instances))
            message = "no sandbox instance for this directory."
            hint = (
                "cd into a registered project, or run `sb init` / `sb ensure` "
                "to create one."
            )
            # Keep the machine-readable recovery contract stable even when the
            # registry is empty.  The global inventory and explicit selector
            # are useful guidance in both cases; omitting them made the JSON
            # shape depend on unrelated host state and broke clients/tests.
            hint += " Use `sb instances --json` for the global inventory, " \
                    "or pass `--instance NAME` for a known instance."
            _die_status_resolution(args, "instance_context_missing", message, hint)
    elif inner_local_observation and explicit and chosen not in instances:
        # A named selector remains an explicit selector even when the staged
        # root owns a valid default.  Preserve the ordinary unknown-instance
        # failure rather than silently switching to that default.
        die(f"unknown instance '{chosen}'. "
            f"Known: {', '.join(sorted(instances)) or '(none)'}.", 2)
    elif chosen not in instances and args.cmd not in PROJECT_ROUTED and not durable_exec and not direct_instance_exec:
        die(f"unknown instance '{chosen}'. "
            f"Known: {', '.join(sorted(instances)) or '(none)'}.")
    args.resolved_instance = chosen

    # WordPress-only legacy handlers retain their historical parser/dispatch
    # names, but capability checks happen at the composition boundary before
    # any handler can regenerate files or touch a runtime. Generic adapters
    # therefore receive a structured unsupported-capability error instead of a
    # late KeyError or an accidental WP mutation.
    required = CLI_CAPABILITIES.get(args.cmd)
    if required and chosen is not None and args.cmd not in REXENV_DISPATCHED:
        # Only these reach RexEnv (sandbox.runtimes.rexenv.dispatch); the rest
        # of the wordpress.cli commands are Docker-only.
        from sandbox.runtimes.rexenv.composition import is_rexenv_record
        if is_rexenv_record(_core().registry_find_instance(chosen)):
            die(f"`sb {args.cmd}` is not supported on RexEnv instance '{chosen}' yet; "
                f"supported: {', '.join(sorted(REXENV_DISPATCHED))}, exec, status.")
    if required and chosen is not None:
        capability_error = preflight_instance_capability(cfg, chosen, required)
        if capability_error is not None:
            die(capability_error.message)

    # An automatic relocation re-execs the original command with a marker.
    # Finalize it immediately before the ordinary dispatch path can write
    # Compose or its environment.  In particular, stale PHP-extension
    # identity must raise a bounded migration error while no generated file
    # has been touched.  A successful finalizer already regenerated Compose,
    # so only that routine write is skipped for this invocation; the legacy
    # environment file is still refreshed below.  Keeping this after target
    # resolution and capability preflight preserves the historical ordering
    # for commands that must refuse an invalid target first.
    auto_migration_finalized = False
    if args.cmd != "ensure" and not predispatch_skip:
        from sandbox.commands.migrate import finalize_auto_migration
        auto_migration_finalized = finalize_auto_migration(cfg)

    # (Re)generate per-instance compose files so they're always in sync with the
    # registered instances. Cheap + idempotent.
    # Global resource observation neither consumes nor updates per-instance
    # runtime files.  Avoiding these legacy rewrites keeps status read-only and
    # removes unrelated initialization from its bounded request path.
    bounded_resource_status = (
        args.cmd == "resources" and getattr(args, "action", None) == "status"
    )
    # Global instance inventory is observational.  It must not download the
    # shared wp-cli asset or regenerate Compose before it can report state;
    # those writes can block on an unavailable network even when the registry
    # query itself is local and read-only.
    bounded_instance_inventory = args.cmd == "instances"
    # The guide and the job reads use no Compose file either: rendering them all
    # was most of the time of a `job-status` on a server.
    file_free_read = args.cmd == "guide" or args.cmd in _READ_ONLY_JOB_COMMANDS
    # Project-routed ensure owns its ready-path attestation.  Pre-writing
    # Compose or the legacy environment here would mutate persistent state
    # before it can refuse a stale live mount set.
    ensure_attestation_gate = args.cmd == "ensure" and args.cmd in PROJECT_ROUTED
    if (not predispatch_skip and not bounded_resource_status and
            not bounded_instance_inventory and not file_free_read and
            args.cmd != "secrets" and not ensure_attestation_gate):
        if not auto_migration_finalized:
            write_compose_files(cfg)
        # Keep the legacy `.env` populated so anyone still invoking the
        # checked-in docker-compose.yml directly (out-of-tree scripts, older
        # skills) doesn't break. New flow ignores this file.
        write_env_for_compose(cfg)

    # Dispatch via the command registry (populated by sandbox.commands.* imports).
    # `apply --project-dir` → in-place reconcile; bare `apply` → setup alias.
    handler = (COMMANDS["setup"] if (args.cmd == "apply"
                                     and not getattr(args, "project_dir", None))
               else COMMANDS[args.cmd])
    _local_selection_notice(args)
    try:
        handler(cfg, args)
    except RemoteJobAdmissionError as exc:
        _dispatch_remote_admission_error(exc, args)
    except RemoteJobTransportError as exc:
        _dispatch_remote_transport_error(exc, args)
    except Exception as exc:  # noqa: BLE001 - only known transient remote failures are mapped
        mapped = _transient_remote_error(exc, args)
        if mapped is None:
            raise
        _dispatch_remote_transport_error(mapped, args)



if __name__ == "__main__":
    from sandbox.cli_errors import ErrorBoundary
    with ErrorBoundary():
        main()
