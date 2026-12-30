from __future__ import annotations
import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
import types as _types
from contextlib import contextmanager
import io
import threading
from contextlib import redirect_stdout, redirect_stderr



from sandbox.core import *  # noqa: F401,F403

from sandbox.registry import register
from sandbox.application.context import (
    managed_native_instance_selected, preflight_instance_capability,
    preflight_project_capability,
)
import sandbox.core._remote as _remote
from sandbox.wp_argv import is_eval_file_stdin, requires_stdin, staging_command


def _timeout_stream(value) -> str:
    """Normalize partial ``TimeoutExpired`` output without changing streams."""
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode(errors="replace")
    return str(value)


def _print_stream(value, *, stderr: bool = False) -> None:
    if not value:
        return
    print(value, end="" if value.endswith("\n") else "\n", file=sys.stderr if stderr else sys.stdout)


def _reject_ignored_post_list_search(argv: list[str]) -> None:
    """Fail closed for the common, but unsupported, ``post list --search`` spelling.

    ``wp post list`` forwards query arguments to ``WP_Query``.  ``search`` is
    not a ``WP_Query`` query var, so WP-CLI accepts the option but silently
    returns an unfiltered list.  That is especially dangerous when the output
    feeds a delete/update loop.  Keep the raw passthrough contract for every
    other command, but make this known unsafe spelling explicit and point to
    the supported ``s`` query var instead.
    """
    if len(argv) < 2 or argv[:2] != ["post", "list"]:
        return
    for index, token in enumerate(argv[2:], start=2):
        if token == "--search":
            value = argv[index + 1] if index + 1 < len(argv) else ""
            if not value or value.startswith("-"):
                die("wp post list does not support --search; no command was "
                    "executed. Use --s=<term> or validate explicit IDs.")
            die("wp post list does not support --search; WP_Query would "
                "ignore it and return an unfiltered list. Use "
                "--s=<term> or validate explicit IDs before destructive "
                "actions.")
        if token.startswith("--search="):
            die("wp post list does not support --search; WP_Query would "
                "ignore it and return an unfiltered list. Use "
                "--s=<term> or validate explicit IDs before destructive "
                "actions.")


def _reject_redundant_wp_token(argv: list[str]) -> None:
    """Explain the common ``sb wp -- wp ...`` double-wrapper typo."""
    if argv and argv[0] == "wp":
        die("do not repeat the `wp` executable after `sb wp`; pass the "
            "WP-CLI command directly, for example: "
            "`./sb wp -- --require=FILE eval-file SCRIPT.php`. "
            "No command was executed.")


def _clean_eval_parse_diagnostic(argv: list[str], stdout: str, stderr: str) -> tuple[str, str]:
    """Remove only WP's duplicate generic wrapper around an eval parse error."""
    if not argv or argv[0] != "eval":
        return stdout, stderr
    combined = f"{stdout}\n{stderr}"
    if not re.search(r"\b(?:php\s+)?parse\s+error\b", combined, flags=re.IGNORECASE):
        return stdout, stderr
    wrapper = re.compile(
        r"(?im)^[ \t]*(?:error:\s*)?there has been a critical error on this website\.?[ \t]*(?:\r?\n|$)"
    )
    return wrapper.sub("", stdout), wrapper.sub("", stderr)


def _is_option_get_probe(argv: list[str]) -> bool:
    """Return whether argv is the narrow optional-option probe contract."""
    return len(argv) >= 3 and argv[:2] == ["option", "get"]


def _reports_missing_option(stdout: str, stderr: str) -> bool:
    """Recognize WP-CLI's missing-option diagnostic without hiding transport errors."""
    text = f"{stdout}\n{stderr}".lower()
    return bool(
        re.search(r"could not get.{0,160}\boption\b", text)
        or re.search(r"\boption\b.{0,160}(?:does not exist|not found)", text)
    )


_PLUGIN_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


def _plugin_deactivate_request(argv: list[str]) -> tuple[list[str], int] | None:
    """Parse the safe, positional part of ``plugin deactivate``.

    The partial-result mode must know exactly which operands are plugin slugs;
    reject option-before-slug and ``--all`` forms rather than guessing around
    WP-CLI options that may consume a following value.
    """
    if len(argv) < 3 or argv[:2] != ["plugin", "deactivate"]:
        return None
    slugs: list[str] = []
    index = 2
    while index < len(argv) and not argv[index].startswith("-"):
        slug = argv[index]
        if not _PLUGIN_SLUG_RE.fullmatch(slug):
            return None
        slugs.append(slug)
        index += 1
    if not slugs:
        return None
    return slugs, index


def _plugin_list_state(instance: str) -> dict[str, str] | None:
    """Read installed plugin state for an explicit partial deactivation."""
    try:
        result = wpcli(
            ["plugin", "list", "--fields=name,status", "--format=json",
             "--skip-plugins"],
            instance=instance, check=False, capture=True,
        )
    except Exception:
        return None
    if getattr(result, "returncode", None) not in (None, 0):
        return None
    output = getattr(result, "stdout", "") or ""
    if isinstance(output, bytes):
        output = output.decode("utf-8", errors="replace")
    try:
        rows = json.loads(output)
    except (TypeError, ValueError):
        return None
    if not isinstance(rows, list):
        return None
    states: dict[str, str] = {}
    for row in rows:
        if not isinstance(row, dict):
            return None
        name, status = row.get("name"), row.get("status")
        if not isinstance(name, str) or not _PLUGIN_SLUG_RE.fullmatch(name):
            return None
        if not isinstance(status, str) or not status.strip():
            return None
        states[name] = status.strip().lower()
    return states


def _run_plugin_deactivate_allow_missing(argv: list[str], instance: str) -> None:
    """Run an explicit, typed partial deactivation without masking failures."""
    parsed = _plugin_deactivate_request(argv)
    if parsed is None:
        die("--allow-missing for plugin deactivate requires one or more plugin "
            "slugs before WP-CLI options; --all is not supported")
    requested, option_start = parsed
    states = _plugin_list_state(instance)
    if states is None:
        die("could not verify the installed plugin list; no deactivation was "
            "attempted")
    missing = sorted({slug for slug in requested if slug not in states})
    inactive = sorted({slug for slug in requested if states.get(slug) == "inactive"})
    skipped = set(missing) | set(inactive)
    attempted = []
    for slug in requested:
        if slug not in skipped and slug not in attempted:
            attempted.append(slug)
    warnings = False
    if attempted:
        command = [*argv[:2], *attempted, *argv[option_start:]]
        try:
            result = wpcli(command, instance=instance, check=False, capture=True)
        except Exception:
            result = None
        if result is None or getattr(result, "returncode", None) not in (None, 0):
            _print_stream(getattr(result, "stdout", None) if result else None)
            _print_stream(getattr(result, "stderr", None) if result else None, stderr=True)
            code = getattr(result, "returncode", 1) if result else 1
            die(f"wp command failed with exit code {code}", code=code or 1)
        warnings = bool((getattr(result, "stderr", "") or "").strip())
    status = "partial" if missing else "complete"
    print(json.dumps({
        "ok": True,
        "status": status,
        "command": ["plugin", "deactivate"],
        "requested": requested,
        "deactivated": attempted,
        "absent": missing,
        "already_inactive": inactive,
        "warnings": warnings,
    }, sort_keys=True))


def _stage_host_package_paths(
    argv: list[str], instance: str, project_root: str | Path | None = None,
) -> tuple[list[str], list[Path]]:
    """Expose supported host file paths through the Docker download-cache mount."""
    found = staging_command(argv)
    if _is_herd_instance(instance) or found is None:
        return list(argv), []
    command, operand_start = found
    staged: list[Path] = []
    rewritten = list(argv)
    cache = Path(RUNTIME_DIR) / "dl-cache" / "wp-http"
    base = Path(project_root).expanduser() if project_root else Path.cwd()
    operands = [index for index in range(operand_start, len(argv))
                if argv[index] != "--" and not argv[index].startswith("-")]
    if command == ("eval-file",):
        # Only the script is a host file; what follows belongs to the script,
        # and `eval-file -` reads the script from stdin.
        first = next((index for index in range(operand_start, len(argv))
                      if argv[index] == "-" or not argv[index].startswith("-")), None)
        operands = [first] if first is not None and argv[first] != "-" else []
    for index in operands:
        token = argv[index]
        source = Path(token).expanduser()
        if not source.is_absolute():
            source = (base / source).resolve()
        try:
            if not source.is_file() or source.is_symlink():
                continue
            size = source.stat().st_size
            if size <= 0 or size > 512 * 1024 * 1024:
                raise ValueError("local file must be a regular file no larger than 512 MiB")
            cache.mkdir(parents=True, exist_ok=True)
            suffix = source.suffix if re.fullmatch(r"\.[A-Za-z0-9]{1,16}", source.suffix) else ""
            temporary = cache / f".sandbox-host-package-{os.getpid()}-{len(staged)}{suffix}"
            staged.append(temporary)  # before the copy, so a partial one is cleaned up too
            shutil.copyfile(source, temporary)
            temporary.chmod(0o644)
            rewritten[index] = f"/sandbox-dl-cache/{temporary.name}"
        except (OSError, ValueError) as exc:
            for path in staged:
                path.unlink(missing_ok=True)
            die(f"could not stage local file for the container: {exc}")
    return rewritten, staged


def _absolutize_project_requires(
    argv: list[str], project_root: str | Path | None = None,
) -> list[str]:
    """Resolve a relative ``--require=FILE`` against the project, not WordPress.

    WP-CLI resolves ``--require`` from its own working directory (the WordPress
    root), so a project-relative fixture path fails with "Required file does
    not exist". The project checkout is mounted at its host path, so the
    absolute host path is what WP-CLI can load. Only an existing regular file
    inside the project is rewritten; anything else passes through unchanged.
    """
    base = (Path(project_root).expanduser() if project_root else Path.cwd()).resolve()
    rewritten = list(argv)
    for index, token in enumerate(argv):
        if token == "--":
            break
        if not token.startswith("--require="):
            continue
        value = token[len("--require="):]
        if not value or Path(value).is_absolute() or value.startswith("~"):
            continue
        candidate = (base / value).resolve()
        try:
            candidate.relative_to(base)
        except ValueError:
            continue
        if candidate.is_file():
            rewritten[index] = f"--require={candidate}"
    return rewritten


def _remote_project_slug(project_root: Path) -> str:
    return _remote.deploy_target_slug(project_root)


def _stdin_is_char_device_or_closed(fd: int = 0) -> bool:
    """True when stdin (fd 0) is a character device (such as a terminal) or closed."""
    try:
        if sys.stdin is not None and getattr(sys.stdin, "closed", False):
            return True
        st = os.fstat(fd)
        import stat
        return stat.S_ISCHR(st.st_mode)
    except (OSError, ValueError, AttributeError):
        return True


def _cmd_remote_wp(cfg, args, pt: list[str], *, allow_missing: bool) -> None:
    """Run WP-CLI through the authenticated co-located remote controller."""
    if requires_stdin(pt):
        die("remote wp does not support stdin; pass the value as an argument, or for eval-file, a path")
    if getattr(args, "run_async", False):
        die("remote wp does not support --async; use a finite --timeout and inspect state before retrying")
    if getattr(args, "instance", None):
        die("remote wp is project-scoped and cannot combine --instance; use --project-dir and an exact --label")
    project_dir = getattr(args, "project_dir", None) or str(Path.cwd())
    try:
        project = _core().load_project_config(project_dir)
    except Exception as exc:
        die(f"could not resolve remote WordPress project: {exc}")
    root = Path(project.get("root") or project_dir).expanduser().resolve()
    if project.get("kind", "wordpress") != "wordpress":
        die("project kind 'compose' does not support WordPress CLI; use sb exec for generic Compose")
    label = getattr(args, "label", None) or "default"
    capability_error = preflight_project_capability(
        cfg, str(root), "wordpress.cli", label=label,
    )
    if capability_error is not None:
        die(capability_error.message)
    remote_name = getattr(args, "remote", None)
    remote = _remote.get_remote(remote_name)
    if not isinstance(remote, dict):
        die(f"remote {remote_name!r} is not registered")
    if remote.get("provisioned") is not True:
        die(f"remote {remote_name!r} is not provisioned")
    try:
        result = _remote.remote_wp_cli(
            remote,
            project_slug=_remote_project_slug(root),
            label=label,
            argv=pt,
            timeout=getattr(args, "timeout", 60),
            allow_missing=allow_missing,
        )
    except (RuntimeError, ValueError) as exc:
        die(str(exc))
    _print_stream(result.get("stdout", ""))
    _print_stream(result.get("stderr", ""), stderr=True)
    exit_code = result.get("exit_code", 0)
    if isinstance(exit_code, bool) or not isinstance(exit_code, int):
        exit_code = 1
    status = result.get("status")
    error = result.get("error") if isinstance(result.get("error"), dict) else {}
    overflow = error.get("code") == "wp_cli_output_overflow"
    valid_mapping = (
        (status == "complete" and exit_code == 0)
        or (status == "failed" and exit_code not in {0, 124} and not overflow)
        or (status == "unknown" and (
            exit_code == 124 or (exit_code == 125 and overflow)
        ))
    )
    if not valid_mapping:
        die("remote WP-CLI completion evidence is invalid; completion is unknown", code=1)
    if exit_code:
        raise SystemExit(max(1, min(exit_code, 255)))


_STACK_SLUG = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
STACK_WP_DEFAULT_SERVICE = "wordpress"


def stack_wp_host_exec_argv(*, remote: str, stack: str, service: str | None,
                            timeout: int, as_json: bool, wp_args: list[str],
                            strict: bool = False, without_input: bool = False,
                            stdin_wait: int | None = None) -> list[str]:
    """The ``sb host exec`` argv that runs ``wp WP_ARGS`` in a hosted stack.

    A timeout of at most 95 seconds keeps the server job's deadline (timeout
    plus kill grace and lease release) within the 120-second reserved
    ``server-exec`` fast lane of decision 0002.
    """
    service = service or STACK_WP_DEFAULT_SERVICE
    if not _STACK_SLUG.fullmatch(stack):
        die(f"--stack must be a recorded stack slug, not {stack!r}", code=2)
    if not _STACK_SLUG.fullmatch(service):
        die(f"--service must be a Compose service name, not {service!r}", code=2)
    return ((["--strict-runtime"] if strict else []) + [
        "host", "exec", "--remote", remote, "--name", stack, "--service", service,
        "--timeout", str(int(timeout))] + (["--json"] if as_json else [])
        + (["--no-stdin"] if without_input else [])
        + (["--stdin-wait", str(stdin_wait)] if stdin_wait is not None else [])
        + ["--", "wp", *wp_args])


def _cmd_stack_wp(args, pt: list[str]) -> None:
    """Hand ``sb wp --remote R --stack S`` to ``sb host exec`` in this process slot."""
    if getattr(args, "run_async", False):
        die("wp --stack does not support --async; use a finite --timeout", code=2)
    if getattr(args, "allow_missing", False):
        die("wp --stack does not support --allow-missing; no command was executed.", code=2)
    if getattr(args, "project_dir", None):
        die("wp --stack targets a hosted stack, not a project; drop --project-dir", code=2)
    from sandbox.remote_runtime.verdict import strict_requested
    argv = stack_wp_host_exec_argv(
        remote=args.remote, stack=args.stack, service=getattr(args, "service", None),
        timeout=getattr(args, "timeout", None) or 60, as_json=bool(getattr(args, "json", False)),
        wp_args=pt, strict=strict_requested(),
        without_input=bool(getattr(args, "exec_without_input", False)),
        stdin_wait=getattr(args, "exec_stdin_wait", None))
    entry = Path(__file__).resolve().parents[2] / "sb"
    sys.stdout.flush()
    sys.stderr.flush()
    # Replace this process: host exec owns its dispatch, stdin, result and exit code.
    os.execv(sys.executable, [sys.executable, str(entry), *argv])


def cmd_wp(cfg, args) -> None:
    stack = getattr(args, "stack", None)
    if stack is not None and not getattr(args, "remote", None):
        die("--stack requires --remote R; no command was executed.", code=2)
    if stack is None and (getattr(args, "service", None) is not None or getattr(args, "json", False)):
        die("--service and --json are only valid with --remote R --stack SLUG", code=2)
    if stack is None and (getattr(args, "exec_without_input", False)
                          or getattr(args, "exec_stdin_wait", None) is not None):
        die("-n and --stdin-wait are only valid with --remote R --stack SLUG", code=2)
    if stack is not None:
        pt = list(getattr(args, "passthrough", None) or [])
        if pt and pt[0] == "--":
            pt = pt[1:]
        if not pt:
            die("usage: ./sb wp --remote R --stack SLUG [--service S] -- <wp-cli args>", code=2)
        _reject_redundant_wp_token(pt)
        _cmd_stack_wp(args, pt)
        return
    if not getattr(args, "remote", None):
        error = preflight_instance_capability(
            cfg, args.resolved_instance, "wordpress.cli",
        )
        if error is not None:
            die(error.message)
    if not args.passthrough:
        die("usage: ./sb wp <wp-cli args>")
    pt = list(args.passthrough)
    if pt and pt[0] == "--":
        pt = pt[1:]
    if not pt:
        die("usage: ./sb wp <wp-cli args>")
    _reject_redundant_wp_token(pt)
    allow_missing = bool(getattr(args, "allow_missing", False))
    plugin_partial = _plugin_deactivate_request(pt)
    if allow_missing and not (_is_option_get_probe(pt) or plugin_partial):
        die("--allow-missing is only valid with `option get KEY` or an explicit "
            "`plugin deactivate SLUG...` command; no command was executed.")
    _reject_ignored_post_list_search(pt)
    if getattr(args, "remote", None):
        _cmd_remote_wp(cfg, args, pt, allow_missing=allow_missing)
        return
    if allow_missing and plugin_partial:
        if getattr(args, "run_async", False):
            die("--allow-missing plugin deactivation requires synchronous state "
                "inspection; remove --async or use a normal WP-CLI command")
        _run_plugin_deactivate_allow_missing(pt, args.resolved_instance)
        return
    # `./sb wp --async <args>` runs the command as a background job (spec 004).
    if getattr(args, "run_async", False):
        if requires_stdin(pt):
            die("async wp does not support stdin; pass the value as an argument, or for eval-file, a path")
        if managed_native_instance_selected(args.resolved_instance) is not None:
            die("managed-native async wp requires an adapter-native durable "
                "transport; host/legacy job fallback is disabled")
        from sandbox.commands.jobs import launch_job
        jid = launch_job(args.resolved_instance, pt)
        print(jid)
        print(f"started background job {jid}", file=sys.stderr)
        print(f"  poll:   ./sb job {jid}", file=sys.stderr)
        print(f"  follow: ./sb job {jid} --follow", file=sys.stderr)
        print(f"  kill:   ./sb job {jid} --kill", file=sys.stderr)
        return
    if managed_native_instance_selected(args.resolved_instance) is not None:
        if requires_stdin(pt):
            die("managed-native wp does not support stdin; pass the value as an argument, or for eval-file, a path")
    if is_eval_file_stdin(pt) and _stdin_is_char_device_or_closed():
        die("eval-file - requires a piped script; stdin is a character device or closed. Pass a script path instead.")
    pt = _absolutize_project_requires(pt, getattr(args, "project_dir", None))
    pt, staged_packages = _stage_host_package_paths(
        pt, args.resolved_instance, getattr(args, "project_dir", None),
    )
    # Keep direct command namespaces (including out-of-tree callers/tests)
    # aligned with the parser's bounded synchronous default.
    timeout = getattr(args, "timeout", 60)
    try:
        result = wpcli(pt, instance=args.resolved_instance, check=False,
                       capture=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        # subprocess.run may return partial output on a timeout. Preserve each
        # stream exactly where it belongs, then make the completion uncertainty
        # explicit: a caller must inspect before retrying or choose --async.
        _print_stream(_timeout_stream(getattr(exc, "stdout", None)
                                      or getattr(exc, "output", None)))
        _print_stream(_timeout_stream(getattr(exc, "stderr", None)), stderr=True)
        die(
            f"wp command timed out after {timeout} seconds; completion is "
            "unknown—inspect state before retrying, or use --async for long work",
            code=124,
        )
    finally:
        for path in staged_packages:
            path.unlink(missing_ok=True)
    stdout = getattr(result, "stdout", "") or ""
    stderr = getattr(result, "stderr", "") or ""
    returncode = int(getattr(result, "returncode", 0) or 0)
    stdout, stderr = _clean_eval_parse_diagnostic(pt, stdout, stderr)
    if (getattr(args, "allow_missing", False) and returncode
            and _reports_missing_option(stdout, stderr)):
        print('{"present":false,"value":null}')
        return
    if stdout:
        print(stdout, end="")
    if stderr:
        print(stderr, end="" if stderr.endswith("\n") else "\n", file=sys.stderr)
    if returncode:
        if "you have requested is not installed" in stderr + stdout:
            owner = registry_find_instance(args.resolved_instance) or {}
            if owner.get("root"):
                label = owner.get("label") or "default"
                selector = f" --label {label}" if label != "default" else ""
                print("This instance has no WordPress site. Finish its setup with: ./sb ensure "
                      f"--local --project-dir {shlex.quote(str(owner['root']))}{selector}",
                      file=sys.stderr)
        die(f"wp command failed with exit code {returncode}", code=returncode)

def cmd_seed(cfg, args) -> None:
    if not args.file:
        die("usage: ./sb seed <file-in-runtime/seeds>")
    # Containers mount runtime/seeds at /seeds; herd reads the host path.
    seed = (str(RUNTIME_DIR / "seeds" / args.file)
            if _is_herd_instance(args.resolved_instance)
            else f"/seeds/{args.file}")
    wpcli(["import", seed, "--authors=create"],
          instance=args.resolved_instance)

def cmd_visit(cfg, args) -> None:
    """Headless-browser inspection of a URL.

    All flags are forwarded to tools/visit/visit.py; this wrapper just
    ensures the venv + Chromium are present, then exec's the runner so
    the user sees its JSON output and exit code directly.
    """
    py = ensure_tools_venv()
    script = TOOLS_DIR / "visit" / "visit.py"
    # The runner already emits one JSON report.  ``passthrough`` is a
    # REMAINDER argument, so a conventional ``--json`` placed after the URL
    # would otherwise be forwarded to the runner and rejected by its parser.
    # Accept it as a harmless output selector for consistency with the other
    # read-only CLI commands.
    passthrough = [value for value in args.passthrough if value != "--json"]
    cmd = [str(py), str(script), *passthrough]
    os.execv(str(py), cmd)

register({
    'wp': cmd_wp,
    'seed': cmd_seed,
    'visit': cmd_visit,
})
