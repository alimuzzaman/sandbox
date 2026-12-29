from __future__ import annotations
import argparse
import copy
import json
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit
import types as _types
from contextlib import contextmanager
import io
import threading
from contextlib import redirect_stdout, redirect_stderr



from sandbox.core import (
    CONFIG_LOCAL, ROOT, RUNTIME_DIR, _cert_paths, _cleanup_herd_route, _core, _herd,
    _proxy_container_running, ask_confirmation,
    _herd_tests_db, _hosts_edit, _local_yaml, _provision_test_harness,
    _valet_proxy_active, _write_local_yaml, active_project_file,
    collect_instance_rows, compose, compose_file, die, ensure_instance, ensure_pyyaml,
    focus_file, info, load_config, ok, proxy_available, regen_caddyfile,
    reload_proxy, resolve_instances, snapshots_dir, stop_proxy_if_idle,
    valet_proxy_remove, wp_dir,
    wpcli, _write_abilities_context,
)
from sandbox.config.init_files import (
    atomic_write_init_file as _atomic_write_init_descriptor,
    validate_init_destination as _validate_init_destination,
)

from sandbox.registry import CommandSpec, register, register_specs
from sandbox.application.context import (
    domain_service, ingress_service, runtime_service, wordpress_runtime_service,
)
from sandbox.runtimes.base import OperationError, OperationRequest
from sandbox.services.redaction import REDACTION_FAILED, redact_structure, redact_text


_GENERIC_INIT_TYPES = frozenset({
    "compose", "generic", "astro", "laravel", "php", "node", "javascript",
})

_GENERIC_INIT_CHOICES = (
    "compose", "generic", "astro", "laravel", "php", "node", "javascript",
)

_WORDPRESS_SCAFFOLD_PLUGIN_SLUGS = (
    "query-monitor", "plugin-check", "mcp-adapter",
)


def _is_explicit_generic_init(args) -> bool:
    """Return whether parsed args select the initialization-only generic path.

    This predicate belongs to the instance command because it describes the
    command's own parser contract. The CLI only asks the resolved
    :class:`~sandbox.registry.CommandSpec` for its predispatch policy, keeping
    generic type knowledge out of the compatibility composition root.
    """
    if getattr(args, "cmd", None) != "init":
        return False
    value = getattr(args, "type", None)
    return isinstance(value, str) and value.strip().lower() in _GENERIC_INIT_TYPES


def configure_init_parser(parser) -> None:
    """Compose the feature-owned ``sb init`` parser beside its handler."""
    parser.add_argument(
        "--project-dir", dest="project_dir", default=None,
        help="project directory (default: current directory)",
    )
    parser.add_argument(
        "--force", action="store_true",
        help="regenerate sandbox.config.json even if one already exists",
    )
    parser.add_argument(
        "--no-test-harness", dest="no_test_harness", action="store_true",
        help="skip provisioning the phpunit test harness",
    )
    parser.add_argument(
        "--type", choices=_GENERIC_INIT_CHOICES,
        help=("explicit generic project type; validate/write config only, "
              "then run sb ensure"),
    )


def generic_init_predispatch_policy(args) -> bool:
    """Skip shared writes for every explicitly routed project initialization.

    The legacy no-type initializer is still allowed to boot WordPress, but an
    explicit ``--project-dir`` (or label) makes that project the authority.
    Shared migration/Compose/env preparation must not run against the
    controller checkout before the project handler resolves its own runtime.
    """
    if getattr(args, "cmd", None) != "init":
        return False
    return bool(
        _is_explicit_generic_init(args)
        or getattr(args, "project_dir", None)
        or getattr(args, "label", None)
    )


def _generic_init_family(value: object) -> str:
    """Return the comparison family for an explicit generic init type.

    The CLI deliberately keeps the caller's raw ``--type`` value for the
    reviewable descriptor.  This helper is only for conflict checks: Node and
    JavaScript are equivalent aliases, while Compose/generic are the broad
    framework-neutral family.
    """
    if not isinstance(value, str):
        return ""
    value = value.strip().lower()
    if value in {"node", "javascript", "js"}:
        return "node"
    if value in {"compose", "generic"}:
        return "compose"
    if value == "laravel-sail":
        return "laravel"
    return value


def _generic_descriptor_document(project_root: Path) -> dict:
    """Read the selected native descriptor for an init conflict check.

    ``load_project_config`` intentionally normalizes kind aliases to
    ``compose``.  Init needs the raw declared kind too, so a request such as
    ``--type laravel`` cannot silently reinterpret an existing explicit
    ``kind: astro``/``kind: wordpress`` document.  This is read-only and is
    kept local to the CLI compatibility surface.
    """
    try:
        from sandbox.config.descriptors import _load_mapping
        # Explicit init is an exact-target operation.  Do not call the
        # general primary_config resolver here: when neither in-tree home has
        # a descriptor it probes Git to discover a shared config home, which
        # both escapes this init boundary and makes a review-only init run a
        # subprocess.  _exact_init_sources validates the same root/nested
        # descriptor family without consulting shared state.
        path, _ = _exact_init_sources(project_root)
        return _load_mapping(path) if path is not None else {}
    except (OSError, ValueError, TypeError):
        # The canonical loader below remains authoritative for malformed or
        # ambiguous descriptors; this helper must not hide that error.
        return {}


def _exact_init_sources(project_root: Path) -> tuple[Path | None, Path | None]:
    """Return only safe regular descriptors at the exact init target."""
    from sandbox.config.descriptors import (
        CONFIG_BASENAMES, CONFIG_SUBDIRECTORY,
    )

    root = project_root.resolve()
    nested_home = root.joinpath(*CONFIG_SUBDIRECTORY)
    try:
        nested_home.resolve().relative_to(root)
    except (OSError, RuntimeError, ValueError) as exc:
        raise ValueError(
            "Sandbox init config directory must stay within the project root"
        ) from exc

    def regular_source(path: Path, label: str) -> Path:
        try:
            path.parent.resolve().relative_to(root)
            path.resolve().relative_to(root)
            metadata = path.lstat()
        except (OSError, RuntimeError, ValueError) as exc:
            raise ValueError(
                f"Sandbox init {label} must stay within the project root"
            ) from exc
        if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
            raise ValueError(
                f"Sandbox init {label} must be a regular non-symlink file"
            )
        return path

    # ``Path.exists`` is false for a dangling symlink. Inspect every exact
    # candidate with lstat semantics before descriptor discovery can miss it.
    homes = (root, root.joinpath(*CONFIG_SUBDIRECTORY))
    for home in homes:
        for name in CONFIG_BASENAMES:
            candidate = home / name
            if candidate.exists() or candidate.is_symlink():
                regular_source(candidate, "native descriptor")

    # Init must inspect only the root and conventional nested config homes.
    # Shared, Git-identity-keyed config is resolved by normal project commands
    # after init; consulting it here would make a fresh target inherit an
    # unrelated descriptor and would run Git during a review-only operation.
    selected = []
    for home in homes:
        first = next((home / name for name in CONFIG_BASENAMES
                      if (home / name).exists()), None)
        if first is not None:
            selected.append(first)
    if len(selected) > 1:
        raise ValueError(
            "ambiguous Sandbox project configuration: primary descriptors "
            f"exist in {root} and {nested_home}; keep exactly one "
            "config home (project root or .config/sandbox)"
        )
    native = regular_source(selected[0], "native descriptor") if selected else None
    wp_env_path = root / ".wp-env.json"
    wp_env = (
        regular_source(wp_env_path, ".wp-env.json")
        if wp_env_path.exists() or wp_env_path.is_symlink() else None
    )
    return native, wp_env


def _load_exact_init_config(sc, project_root: Path) -> dict:
    """Resolve init without allowing an ancestor marker to redirect its root."""
    if project_root == Path.home().resolve():
        raise sc.ConfigError("refusing to initialize the user home as a Sandbox project")
    if not project_root.is_dir():
        raise sc.ConfigError(f"project dir does not exist: {project_root}")
    allowed = getattr(sc, "_is_allowed", None)
    if callable(allowed) and not allowed(project_root):
        raise sc.ConfigError(
            f"path not allowed: {project_root}; projects must live under an allowed "
            "root. Move it under one, or add its parent to SANDBOX_PROJECT_ROOTS "
            "(see docs/cli-first-operation.md).")

    native, wp_env = _exact_init_sources(project_root)
    if native is not None or wp_env is not None or (project_root / ".git").exists():
        resolved = sc.load_project_config(str(project_root))
        if Path(resolved.get("root", "")).resolve() != project_root:
            raise sc.ConfigError("init config resolution escaped the requested project directory")
        return resolved

    # A fresh config-less directory is its own init authority. Do not ask the
    # general project finder, because its ancestor discovery is correct for
    # normal commands but would let a parent checkout redirect scaffold writes.
    resolved = copy.deepcopy(sc.DEFAULTS)
    detector = getattr(sc, "_detect_project_plugin_slug", None)
    detected_slug = detector(project_root) if callable(detector) else None
    resolved.update({
        "kind": "wordpress",
        "root": str(project_root),
        "source": "defaults",
        "slug": detected_slug,
    })
    return resolved


def _wordpress_scaffold_plugins(sc, project_slug: str) -> dict:
    """Return only reviewed built-ins plus this project's own checkout."""
    defaults = sc.DEFAULTS.get("plugins") or {}
    plugins = {
        slug: copy.deepcopy(defaults[slug])
        for slug in _WORDPRESS_SCAFFOLD_PLUGIN_SLUGS
        if slug in defaults
    }
    plugins[project_slug] = "."
    return plugins


def _generic_init_conflict(requested_type: str, descriptor: Mapping,
                           resolved: Mapping) -> str | None:
    """Return a deterministic conflict message, or ``None`` when compatible."""
    requested_family = _generic_init_family(requested_type)
    raw_kind = descriptor.get("kind")
    raw_framework = descriptor.get("framework") or descriptor.get("preset")

    # A WordPress descriptor is never converted implicitly by a generic init
    # request.  This check happens before any runtime call (and before force
    # regeneration) so an accidental type cannot boot or rewrite a plugin.
    resolved_kind = str(resolved.get("kind") or "").strip().lower()
    if resolved_kind != "compose":
        return (f"--type {requested_type!r} conflicts with the existing "
                f"project kind {resolved_kind or 'unknown'!r}; keep the "
                "WordPress descriptor or remove it before generic init")

    # An explicitly declared framework/kind is a stronger signal than the
    # normalized compose kind.  Broad compose/generic declarations can be
    # refined by a specific preset; specific declarations may not be changed
    # in place by a differently typed init request.
    declared = raw_framework if isinstance(raw_framework, str) else raw_kind
    declared_family = _generic_init_family(declared)
    if declared_family and declared_family != "compose":
        if requested_family != declared_family:
            return (f"--type {requested_type!r} conflicts with the existing "
                    f"project type {declared!r}")

    resolved_framework = resolved.get("framework")
    if isinstance(resolved_framework, str) and resolved_framework.strip():
        resolved_family = _generic_init_family(resolved_framework)
        if (resolved_family and resolved_family != "compose"
                and requested_family != resolved_family):
            return (f"--type {requested_type!r} conflicts with the existing "
                    f"project framework {resolved_framework!r}")
    return None


def _finish_generic_init(project_root: Path, requested_type: str,
                         resolved: Mapping) -> None:
    """Report reviewable generic config without starting project processes."""
    framework = resolved.get("framework") or requested_type
    ok(f"validated generic {framework} project configuration")
    print(f"  project: {project_root}")
    print(f"  next: ./sb ensure --project-dir {project_root}")


def _is_wordpress_project(config: dict) -> bool:
    """Return whether a resolved descriptor uses the WordPress schema."""
    return config.get("kind") == "wordpress"


_REDACTION_MARKERS = frozenset({"[REDACTED]", "[REDACTION_FAILED]"})
_RAW_SANDBOX_AUTOLOGIN_QUERY = re.compile(
    r"(?i)(?:[?&;])sandbox_autologin(?:=|[&;#]|$)"
)


def _sandbox_autologin_value(value: object) -> str | None:
    """Return the safe-to-classify ``sandbox_autologin`` query value.

    This helper is deliberately only a classifier.  It never returns a value
    to the caller's output path; the sole caller that needs the raw URL still
    validates the URL and the explicit reveal policy separately.
    """
    if not isinstance(value, str):
        return None
    try:
        parsed = urlsplit(value)
        for name, item in parse_qsl(
                parsed.query, keep_blank_values=True, strict_parsing=False):
            if name.lower() == "sandbox_autologin":
                return item
    except (TypeError, ValueError):
        return None
    return None


def _document_has_sandbox_autologin(document: object) -> bool:
    """Classify raw input as a boolean without returning any of it.

    ``redact_structure`` deliberately turns malformed credential-bearing URLs
    into ``[REDACTION_FAILED]``.  Once that happens the sanitized document no
    longer retains the query name, so record this boolean before redaction.
    It is used only to decide whether to emit the derived status field; a
    producer-supplied status is never an input to this classification.
    """
    if not isinstance(document, Mapping):
        return False
    value = document.get("login_url")
    if not isinstance(value, str):
        return False
    return (_sandbox_autologin_value(value) is not None
            or bool(_RAW_SANDBOX_AUTOLOGIN_QUERY.search(value)))


def _print_ensure_json(document: object, *, sort_keys: bool = False,
                       compact: bool = False, reveal_login: bool = False) -> None:
    """Emit one fail-closed public JSON document for ``sb ensure --json``.

    ``reveal_login`` is the ``--reveal-login`` opt-in and restores the single
    ``login_url`` field after redaction. Default output stays redacted, so the
    guarantee is unchanged for every caller that does not ask. Without the
    opt-in the redacted value still carries the ``sandbox_autologin=``
    parameter name, so consumers cannot distinguish it from a working token by
    shape alone.

    Two records qualify. A LOCAL instance whose URL is loopback-bound: that
    token is a dev credential the caller already owns (stored in
    ``sandbox.local.yml`` under the same UID) and authenticates nothing off
    this machine. And a REMOTE ensure record, which an E2E runner needs for the
    same reason a local one does -- note that a remote instance exposed on a
    public hostname makes the revealed URL an admin credential for anyone who
    obtains it, so it belongs in a gitignored descriptor, never in logs or a
    commit.
    """
    # Preserve this classification before redaction so malformed token-bearing
    # URLs that become ``[REDACTION_FAILED]`` still advertise that the emitted
    # login URL is redacted.  It is a local boolean only; the classification
    # never reaches the output document.  A validated raw URL is emitted only
    # by the explicit reveal path below.
    has_autologin = _document_has_sandbox_autologin(document)
    payload = redact_structure(document)
    if has_autologin and payload == REDACTION_FAILED:
        # A malformed URL can make the recursive redactor fail at the document
        # boundary.  Retain only the marker, not any sibling input fields, so
        # the public JSON can still report the derived redaction state.
        payload = {"login_url": REDACTION_FAILED}
    if isinstance(payload, dict):
        # Discard a producer-supplied status.  ``has_autologin`` is the
        # boolean-only raw-input classification from above; neither the raw
        # URL nor token is copied into this public document.
        payload.pop("login_url_redacted", None)
        revealed = ""
        if (reveal_login and not os.environ.get("SANDBOX_DURABLE_JOB_ID")
                and isinstance(document, Mapping)):
            revealed = _autologin_url_to_reveal(document)
            if revealed:
                payload["login_url"] = revealed
        if has_autologin:
            # ``false`` is reserved for the one path above: a successful,
            # explicitly requested reveal.  A placeholder, unusable URL,
            # non-loopback local target, or already-redacted input is true.
            payload["login_url_redacted"] = not bool(revealed)
    separators = (",", ":") if compact else None
    print(json.dumps(
        payload,
        sort_keys=sort_keys,
        separators=separators,
        default=str,
    ))


def _autologin_url_to_reveal(document: Mapping) -> str:
    """Return the autologin URL the ``--reveal-login`` opt-in may emit.

    A remote ensure record qualifies on the strength of the flag alone: the
    caller selected that remote, and the runner it feeds needs a usable login.
    A local record still has to prove its host is loopback-bound, so a
    deployed or rewritten local URL never leaks a token by accident.
    Empty string when the record carries no autologin token at all.
    """
    value = document.get("login_url")
    token = _sandbox_autologin_value(value)
    if (not isinstance(value, str) or token is None or not token
            or token in _REDACTION_MARKERS):
        return ""
    try:
        parsed = urlsplit(value)
    except ValueError:
        return ""
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        return ""
    target = document.get("target")
    if isinstance(target, Mapping) and target.get("remote"):
        return value
    host = urlsplit(value).hostname or ""
    if host in {"localhost", "::1"} or host.startswith("127."):
        return value
    try:
        resolved = socket.gethostbyname(host)
    except (OSError, ValueError):
        return ""
    return value if resolved.startswith("127.") else ""



def cmd_focus(cfg, args) -> None:
    inst = args.resolved_instance
    ff = focus_file(inst)
    if args.clear:
        if ff.exists():
            ff.unlink()
        _write_abilities_context(inst)
        ok("Cleared plugin focus")
        return
    if not args.slug:
        if ff.exists():
            print(ff.read_text().strip())
        else:
            info("No focused plugin set")
        return
    # Singleton focus invariant: a plugin is focused in AT MOST one
    # instance at a time. Before focusing it here, clear the same plugin's
    # focus on every OTHER instance. This is what lets "focus <plugin>"
    # resolve to exactly one instance later — the plugin name, not the
    # instance name, becomes the unambiguous lookup key.
    #   `--here` is the explicit override: focus here WITHOUT stealing it
    #   from other instances (for deliberate A/B / multi-instance work).
    if not getattr(args, "here", False):
        stolen = []
        for fp in ROOT.glob(".focus.*"):
            other = fp.name[len(".focus."):]
            if other == inst:
                continue
            try:
                matches = fp.read_text().strip() == args.slug
            except OSError:
                continue
            if matches:
                fp.unlink()
                _write_abilities_context(other)
                stolen.append(other)
        if stolen:
            info(f"moved focus of '{args.slug}' here from: "
                 f"{', '.join(stolen)}")

    ff.write_text(args.slug)
    _write_abilities_context(inst)
    ok(f"Focused plugin: {args.slug}")

def _creation_context_argument(args):
    from sandbox.server_config.models import validate_creation_context
    value = getattr(args, 'creation_context_json', None)
    if value is None:
        return None
    if not isinstance(value, str) or len(value.encode()) > 8192:
        raise ValueError('creation_context_invalid')
    return validate_creation_context(json.loads(value))


def cmd_creation_query(cfg, args):
    """Predispatch pure ensure capability/preparation/receipt modes."""
    from sandbox.application.context import creation_query
    try:
        raw = getattr(args, 'creation_prepare_json', None)
        if raw is not None and (not isinstance(raw, str) or len(raw.encode()) > 4096):
            raise ValueError('creation_context_invalid')
        context = _creation_context_argument(args)
        if getattr(args, 'creation_receipt', False) and context is None:
            raise ValueError('creation_context_required')
        result = creation_query(getattr(args, 'project_dir', None) or os.getcwd(),
            label=getattr(args, 'label', None) or 'default', context=context,
            expected_incarnation=getattr(args, 'expected_incarnation', None),
            prepare=json.loads(raw) if raw is not None else None,
            config_file=getattr(args, 'config_file', None),
            capability_kind=getattr(args, 'creation_kind', None),
            capability_runtime_mode=getattr(args, 'creation_runtime_mode', None) or 'compose')
    except (ValueError, OSError) as exc:
        result = {'ok': False, 'schema_version': 1, 'error': {'code': getattr(exc, 'code', 'creation_context_invalid')}}
    print(json.dumps(result, sort_keys=True))
    if not result.get('ok'):
        raise SystemExit(1)


def _domain_port_alternative(domain, fallback_url, *, timeout: float = 1.0):
    """Return ``http://<domain>:<port>`` when it answers, else None.

    Only offered next to the localhost fallback, never instead of it: the name
    resolves only while Sandbox DNS is installed, so it is proven by a TCP
    connect on this machine before it is mentioned.
    """
    port = urlsplit(str(fallback_url or "")).port
    if not port or not isinstance(domain, str) or not domain:
        return None
    try:
        with socket.create_connection((domain, port), timeout=timeout):
            pass
    except (OSError, ValueError):
        return None
    return f"http://{domain}:{port}"


@contextmanager
def _json_progress_guard(args):
    """Redact credentials from progress output printed before ``--json``'s document.

    ``ensure --json`` puts its machine document on the LAST stdout line, so the
    boot/install progress above it still reaches the terminal and its logs.
    That progress must never carry what the document itself redacts (the
    loopback autologin URL and token), whether or not ``--reveal-login`` asks
    for the final document to include it.
    """
    if not getattr(args, "json", False):
        yield
        return
    from sandbox.commands._output import redacted_output, stdout_to_stderr
    # stdout is reserved for the JSON document: progress from this process
    # and from child processes (compose, wp-cli) goes to stderr so a caller
    # that parses the whole of stdout gets exactly one JSON line.
    with stdout_to_stderr(), redacted_output():
        yield


def cmd_ensure(cfg, args) -> None:
    """`./sb ensure [--project-dir DIR]` — boot the instance for a project
    directory (create-if-missing) and print its URL. The MCP server's
    ensure_instance tool wraps this; also usable by hand."""
    if not getattr(args, "local", False):
        from sandbox.commands.lifecycle import _remote_lifecycle
        with _json_progress_guard(args):
            remote_result = _remote_lifecycle(cfg, args, "ensure")
        if remote_result is not None and getattr(args, "json", False):
            _print_ensure_json(remote_result, sort_keys=True,
                               reveal_login=getattr(args, "reveal_login", False))
            if remote_result.get("ok") is False:
                raise SystemExit(1)
        elif remote_result is not None:
            if remote_result.get("ok") is False:
                error = remote_result.get("error")
                message = (
                    error.get("message") if isinstance(error, dict)
                    else str(error or "remote ensure failed")
                )
                remedy = remote_result.get("remedy")
                if remote_result.get("status") == "blocked" and isinstance(remedy, str) \
                        and remedy.startswith("./sb "):
                    message = f"{message}. Nothing was transferred. Remedy: {remedy}"
                die(redact_text(message))
            print(f"remote workspace {getattr(args, 'workspace', None) or getattr(args, 'label', 'default')}: ready")
        if remote_result is not None:
            return
    sc = _core()
    pd = getattr(args, "project_dir", None) or os.getcwd()
    label = getattr(args, "label", None)
    create = getattr(args, "create", False)
    try:
        with _json_progress_guard(args):
            result = wordpress_runtime_service(cfg).invoke(OperationRequest(
                project_root=pd,
                operation="ensure",
                label=label or "default",
                arguments={"create": create, "config_file": getattr(args, "config_file", None),
                           "runtime": getattr(args, "runtime", None),
                           "creation_context": _creation_context_argument(args),
                           "expected_incarnation": getattr(args, "expected_incarnation", None)},
            ))
    except (sc.ConfigError, ValueError) as e:
        message = str(e)
        if getattr(args, "json", False):
            error = {"code": getattr(e, "code", "config_error"), "message": message}
            if getattr(e, "plugin_failures", None):
                error["plugins"] = e.plugin_failures
            _print_ensure_json({"ok": False, "error": error}, compact=True)
            raise SystemExit(1)
        die(redact_text(message))
    if isinstance(result, OperationError):
        if getattr(args, "json", False):
            _print_ensure_json({
                "ok": False,
                "error": {"code": result.code, "message": result.message},
            }, compact=True)
            raise SystemExit(1)
        die(redact_text(result.message))
    entry = dict(result.data)
    if entry.get('lookup_only'):
        if getattr(args, 'json', False):
            _print_ensure_json(entry)
        else:
            receipt = entry['creation_receipt']
            print(f"instance '{receipt['instance_id']}': {receipt['relation']}; original ensure {receipt['completion']} (retained receipt; no replay)")
        return
    status = entry.get("status") if isinstance(entry, dict) else None
    if not isinstance(entry, dict) or "instance" not in entry or entry.get("ok") is False or (status and status != "ready"):
        # A runtime that refuses returns its own typed result, not an instance
        # record; crashing on the missing key hid the actual reason from the
        # operator and printed a traceback instead.
        reason = (entry or {}).get("reason") if isinstance(entry, dict) else None
        detail = (entry or {}).get("error") if isinstance(entry, dict) else None
        error = detail if isinstance(detail, dict) else None
        code = (reason.get("code") if isinstance(reason, dict) else reason) \
            or (error.get("code") if error else None) \
            or (entry.get("code") if isinstance(entry, dict) else None)
        # A runtime that succeeds without an instance record is not a failure.
        # Managed-native reports a backend and health instead of the Compose
        # instance entry, and printing "instance is not ready: ready" for a
        # working instance is worse than useless.
        if isinstance(entry, dict) and entry.get("ok") and (status == "ready" or status is None):
            if getattr(args, "json", False):
                _print_ensure_json(
                    entry,
                    compact=True,
                    reveal_login=getattr(args, "reveal_login", False),
                )
            else:
                backend = entry.get("backend") or {}
                where = (f"{backend.get('address')}:{backend.get('port')}"
                         if backend.get("address") else entry.get("state", "ready"))
                ok(f"Instance ready: {where}")
            return
        # A failure is the one result an operator most needs the detail of. The
        # runtime already reports which step it failed after and why; printing
        # the code alone made a 34-minute provisioning failure indistinguishable
        # from any other, so emit the whole payload under --json and the
        # message plus the completed steps otherwise.
        if getattr(args, "json", False):
            if status and status != "ready" and entry.get("ok") is not False:
                entry = dict(entry, ok=False)
            _print_ensure_json(entry, compact=True)
            raise SystemExit(1)
        message = (reason.get("message") if isinstance(reason, dict) else None) \
            or (error.get("message") if error else None)
        failed_after = reason.get("failed_after") if isinstance(reason, dict) else None
        summary = f"instance is not ready: {code or detail or status or 'no reason reported'}"
        if message and message != code:
            summary += f": {message}"
        if failed_after:
            summary += f" (completed: {', '.join(str(step) for step in failed_after)})"
        die(redact_text(summary))
    if getattr(args, "json", False):
        # Compact single line as the LAST stdout line so the MCP server can
        # parse it past any boot/progress output above. The record here is
        # always a local instance -- the remote branch returned long before,
        # honouring --reveal-login on its own record.
        _print_ensure_json(entry, reveal_login=getattr(args, "reveal_login", False))
        if entry.get("ok") is False or (status and status != "ready"):
            raise SystemExit(1)
    else:
        ok(f"instance '{entry['instance']}' ready at {entry['url']}")
        domain = entry.get("domain")
        if domain and str(entry.get("url", "")).startswith("http://localhost:"):
            # The clean URL is configured but its proxy route did not answer,
            # so site_url fell back to the published port. Say so instead of
            # silently handing out a different URL than the one configured.
            print(f"  note:    clean URL {domain} did not answer through the Sandbox "
                  "proxy (another app may hold port 80/443, e.g. OrbStack); using the "
                  "per-port URL. Diagnose with `./sb doctor`.")
            alternative = _domain_port_alternative(domain, entry.get("url"))
            if alternative:
                # Proven reachable here, but not adopted automatically: on a
                # box without Sandbox DNS the name would not resolve at all.
                print(f"  note:    {alternative} also answers on this machine and keeps "
                      "the configured name; use it where a localhost URL is refused.")
        runtime = entry.get("runtime") if isinstance(entry.get("runtime"), Mapping) else {}
        if runtime.get("adapter") == "rexenv":
            print(f"  runtime: RexEnv ({(entry.get('binding') or {}).get('native_name')})")
            return
        print(f"  project: {entry['root']}")
        if entry.get("kind") == "compose":
            print(f"  kind:    compose  service={entry.get('service')} http={entry.get('http_port')}")
        else:
            print(f"  ports:   WP={entry['wordpress_port']} "
                  f"DB={entry['db_port']} mail={entry['mailpit_port']}")
            print(f"  server:  {entry['server']}  (source: {entry.get('source')})")

def cmd_init(cfg, args) -> None:
    """Initialize a project descriptor, preserving the legacy WordPress boot.

    An explicit generic ``--type`` is intentionally initialization-only: it
    may inspect or write a reviewable Compose descriptor, but project code is
    not started until the operator runs ``sb ensure``.  Omitting ``--type``
    retains the historical WordPress (and already-configured Compose) boot
    behavior for compatibility.
    """
    pd = getattr(args, "project_dir", None) or os.getcwd()
    sc = _core()
    requested_type = getattr(args, "type", None)
    project_root = Path(pd).expanduser().resolve()
    if project_root == Path.home().resolve():
        die("refusing to initialize the user home as a Sandbox project")

    # Keep the raw spelling for the generated, reviewable framework field;
    # parser choices already constrain normal CLI callers, while this guard
    # keeps direct command users from bypassing the same contract.
    if requested_type:
        requested_type = str(requested_type).strip().lower()
        if requested_type not in _GENERIC_INIT_TYPES:
            die(f"unsupported generic project type: {requested_type!r}")

        # ``primary_config`` also sees the conventional nested config home;
        # the root-level fallback keeps small test doubles and old callers
        # compatible with the command's prior ``CONFIG_BASENAMES`` contract.
        try:
            native_path, _wp_env_path = _exact_init_sources(project_root)
        except (OSError, TypeError, ValueError) as exc:
            die(str(exc))

        if native_path is None:
            # Astro's preset is read-only with respect to project execution:
            # it examines package metadata and writes only explicit files.
            if requested_type == "astro":
                from sandbox.runtimes.presets import propose_astro
                descriptor_path = project_root / "sandbox.config.json"
                compose_path = project_root / "sandbox.compose.yml"
                try:
                    # Validate the whole publication set before writing either
                    # file. Each atomic write repeats the check for races.
                    _validate_init_destination(project_root, descriptor_path)
                    _validate_init_destination(project_root, compose_path)
                    propose_astro(project_root)
                except (OSError, TypeError, ValueError) as exc:
                    die(str(exc))
                ok("wrote reviewable Astro Compose and Sandbox configuration")
            else:
                compose_file = next(
                    (project_root / name for name in (
                        "compose.yaml", "compose.yml", "docker-compose.yml",
                    ) if (project_root / name).exists()), None,
                )
                if compose_file is None:
                    die("generic initialization requires an existing compose.yaml, "
                        "compose.yml, or docker-compose.yml; no project command "
                        "was guessed")
                ensure_pyyaml()
                import yaml
                document = yaml.safe_load(compose_file.read_text()) or {}
                services = document.get("services") if isinstance(document, dict) else None
                if not isinstance(services, dict) or not services:
                    die("generic initialization found no Compose services")
                preferred = ("web", "app", "laravel.test", "node", "frontend")
                service = next((name for name in preferred if name in services), next(iter(services)))
                service_doc = services.get(service) or {}
                ports = service_doc.get("expose") or service_doc.get("ports") or []
                internal_port = 80
                if ports:
                    raw = ports[0]
                    raw = (raw.get("target") if isinstance(raw, dict)
                           else str(raw).split(":")[-1].split("/")[0])
                    try:
                        internal_port = int(raw)
                    except (TypeError, ValueError):
                        pass
                config = {
                    "kind": "compose", "framework": requested_type,
                    "compose": {"file": compose_file.name, "service": service,
                                 "internal_port": internal_port, "health_path": "/"},
                }
                try:
                    _atomic_write_init_descriptor(
                        project_root, project_root / "sandbox.config.json",
                        json.dumps(config, indent=2) + "\n",
                    )
                except (OSError, TypeError, ValueError) as exc:
                    die(str(exc))
                ok(f"wrote sandbox.config.json for generic {requested_type} project")

        # Resolve/validate the descriptor after any proposal has been written,
        # but before deciding what (if anything) to boot.  The raw document is
        # retained for explicit kind/framework conflict checks because the
        # schema facade normalizes all generic aliases to ``kind=compose``.
        descriptor = _generic_descriptor_document(project_root)
        try:
            pconf = sc.load_project_config(pd)
        except sc.ConfigError as e:
            die(str(e))
        conflict = _generic_init_conflict(requested_type, descriptor, pconf)
        if conflict:
            die(conflict)
        if pconf.get("kind") == "compose":
            _finish_generic_init(project_root, requested_type, pconf)
            return

    # Legacy/no-type flow below intentionally retains its historical boot and
    # test-harness provisioning behavior.
    try:
        pconf = _load_exact_init_config(sc, project_root)
        native_path, wp_env_path = _exact_init_sources(project_root)
    except (sc.ConfigError, OSError, TypeError, ValueError) as e:
        die(str(e))
    root = Path(pconf["root"])
    has_native = native_path is not None
    base_source = (
        native_path.name if native_path is not None
        else wp_env_path.name if wp_env_path is not None
        else "defaults"
    )
    force = getattr(args, "force", False)

    if pconf.get("kind") == "compose":
        result = runtime_service(cfg).invoke(OperationRequest(
            project_root=str(root), operation="ensure", label="default",
            arguments={"create": True},
        ))
        if isinstance(result, OperationError):
            die(result.message)
        entry = dict(result.data)
        ok(f"generic instance '{entry['instance']}' ready at {entry['url']}")
        print(f"  project: {entry['root']}\n  service: {entry['service']}\n  framework: {entry.get('framework') or 'compose'}")
        return

    # 1. Ensure a native config exists (don't clobber unless --force).
    if has_native and not force:
        info(f"config exists: {base_source} (use --force to regenerate)")
    else:
        # The resolved pconf already carries the canonical schema (defaults
        # merged, .wp-env.json mapped). Persist exactly the schema keys.
        data = {k: pconf.get(k, v) for k, v in sc.DEFAULTS.items()}
        # New WordPress scaffolds opt into the reviewed profile explicitly.
        # Keep existing descriptors (including --force regeneration) unchanged
        # when they omitted the field; generic Compose returns above.
        if _is_wordpress_project(pconf) and not has_native:
            data["phpExtensions"] = {"profile": "wordpress@1"}
        if base_source == "defaults":
            # A fresh descriptor declares only the reviewed built-ins and this
            # checkout. The effective user-global source catalog remains
            # resolvable on demand, but is never serialized as project opt-in.
            project_slug = str(data.get("slug") or root.name).strip()
            data["plugins"] = _wordpress_scaffold_plugins(sc, project_slug)
        elif has_native and force:
            # Regeneration may normalize other schema fields, but it must not
            # turn effective catalog entries into project declarations or
            # replace the project's existing plugin intent with defaults.
            existing = _generic_descriptor_document(root)
            data["plugins"] = copy.deepcopy(existing.get("plugins", {}))
        # Regenerate the SAME native file (preserving an existing .yml/.yaml);
        # scaffold/convert to sandbox.config.json. Writing a fresh .json beside
        # an existing .yml would shadow it (json wins load order) and silently
        # orphan the user's edit surface.
        dest = native_path if has_native else root / "sandbox.config.json"
        if dest.suffix in (".yml", ".yaml"):
            ensure_pyyaml()
            import yaml
            payload = yaml.safe_dump(data, default_flow_style=False,
                                     sort_keys=False)
        else:
            payload = json.dumps(data, indent=2) + "\n"
        try:
            _atomic_write_init_descriptor(root, dest, payload)
        except (OSError, TypeError, ValueError) as exc:
            die(str(exc))
        note = ("converted from .wp-env.json" if base_source == ".wp-env.json"
                else "regenerated" if has_native else "scaffolded")
        ok(f"wrote {dest.name} ({note})")

    # 2. Boot the instance for this project (idempotent).
    try:
        entry = ensure_instance(cfg, str(root))
    except sc.ConfigError as e:
        die(str(e))
    inst = entry["instance"]
    ok(f"instance '{inst}' ready at {entry['url']}")

    # 3. Provision the test harness so `./sb test` runs immediately.
    if not getattr(args, "no_test_harness", False):
        info("Provisioning test harness (cached)…")
        _provision_test_harness(inst, sc.load_project_config(str(root)))
        ok("test harness ready")

    print()
    ok(f"{root.name} is a sandbox project.")
    print(f"  admin:  {entry['url']}/wp-admin")
    print(f"  test:   ./sb test --project-dir {root}")

def _cleanup_instance_routes(cfg, owner) -> None:
    """Persist route cleanup outcomes while project identity is still available."""
    if not owner or not owner.get("root"):
        return
    ingress_result = ingress_service(cfg).cleanup_owner(
        f"{Path(owner['root']).expanduser().resolve()}::{owner.get('label', 'default')}",
    )
    if ingress_result["state"] == "cleanup_incomplete":
        info("ingress cleanup is incomplete; recovery state was retained for retry")
    elif ingress_result["ok"] and ingress_result["mutated"]:
        info("removed unchanged owned incumbent ingress routes")
    try:
        domain_result = domain_service(cfg).cleanup(
            owner["root"], label=owner.get("label", "default"), interactive=False,
        )
    except Exception as exc:
        if not isinstance(exc, (OSError, ValueError)) and exc.__class__.__name__ != "ConfigError":
            raise
        info(f"resolver cleanup could not inspect the project; retained state for retry: {exc}")
        return
    if domain_result.state == "cleanup_incomplete":
        info("resolver cleanup is incomplete; recovery state was retained for retry")
    elif domain_result.ok and domain_result.mutated:
        info("removed owned scoped resolver bindings")


def _refresh_caddy_routes_after_instance_delete() -> None:
    """Rebuild generated routes from the post-delete registry state."""
    try:
        regen_caddyfile(load_config())
        proxy_running = _proxy_container_running()
        if proxy_running and not reload_proxy():
            info("instance was deleted, but Sandbox Caddy did not apply the "
                 "updated routes; run `./sb domains up` to retry")
    except (OSError, RuntimeError, TypeError, ValueError):
        info("instance was deleted, but Sandbox Caddy routes could not be "
             "refreshed; run `./sb domains up` to retry")
    # Spec 082: deleting the last local instance stops the idle proxy. Never
    # raises; unknown state keeps the proxy running.
    stop_proxy_if_idle()


def _cleanup_native_owner(cfg, owner) -> bool:
    """Retain registry identity when conservative native cleanup is incomplete.

    Ingress cleanup remains an independent A-owned transaction.  It is invoked
    while the owner identity exists, but no local registry identity is removed
    until C reports that all of its owned resources were safely reconciled.
    """
    _cleanup_instance_routes(cfg, owner)
    result = runtime_service(cfg).invoke(OperationRequest(
        owner["root"], "destroy", label=owner.get("label", "default"),
    ))
    if isinstance(result, OperationError):
        info(f"native cleanup is blocked; retained identity for retry: {result.code}")
        return False
    data = dict(result.data)
    cleanup = data.get("cleanup") if isinstance(data.get("cleanup"), dict) else {}
    if not result.ok or cleanup.get("complete") is not True:
        info("native cleanup is incomplete; retained identity and recovery state for retry")
        return False
    return True


def _delete_confirm_command(args) -> str:
    import shlex
    argv = ["sb", "instance", "delete", args.name, "--yes"]
    remote_name = getattr(args, "remote", None)
    if remote_name and not getattr(args, "local", False):
        argv += ["--remote", remote_name]
    if getattr(args, "creation_context_json", None) is not None:
        argv += ["--creation-context-json", args.creation_context_json]
    if getattr(args, "expected_incarnation", None) is not None:
        argv += ["--expected-incarnation", args.expected_incarnation]
    return shlex.join(argv)


def _emit_delete_preview(args, preview: dict) -> None:
    """Print what `instance delete` would remove; the caller changes nothing."""
    payload = {"ok": True, "action": "instance-delete", "dry_run": True, "name": args.name,
               "mutations": 0, **preview, "confirm_cmd": _delete_confirm_command(args)}
    if getattr(args, "json", False):
        print(json.dumps(payload, sort_keys=True))
        return
    where = f" on remote '{payload['remote']}'" if payload.get("remote") else ""
    print(f"dry run: `instance delete {args.name}`{where} would remove ({payload.get('kind')}):")
    removal = payload.get("would_remove") or {}
    for key in sorted(removal):
        value = removal[key]
        if isinstance(value, list):
            for item in value:
                print(f"  {key}: {item}")
        elif value not in (None, False, ""):
            print(f"  {key}: {value}")
    print(f"nothing was changed; to delete, run: {payload['confirm_cmd']}")


def _local_delete_preview(owner, kind: str, would_remove: dict) -> dict:
    """Read-only payload for a local `instance delete --dry-run`.

    The caller picks ``kind`` inside the same dispatch the real delete uses, so
    the preview and the delete cannot disagree about the runtime.
    """
    owner = owner if isinstance(owner, Mapping) else {}
    return {"target": "local", "project_root": owner.get("root"),
            "label": owner.get("label"), "kind": kind, "would_remove": would_remove}


def cmd_instance(cfg, args) -> None:
    """Run one instance action; local delete holds its owner's project lock.

    `list` takes no lifecycle lock. A local delete resolves, compares and tears
    down under the owning project's writer lock, so an ensure of that project
    cannot interleave, while other projects are not blocked.
    """
    remote = getattr(args, "remote", None) and not getattr(args, "local", False)
    local_delete = args.action == "delete" and args.name and not remote
    owner = _core().registry_find_instance(args.name) if local_delete else None
    if local_delete and owner is None \
            and len(_core().registry_instance_matches(args.name)) > 1:
        die(f"instance name '{args.name}' is registered by more than one "
            "project; refusing to delete an ambiguous instance")
    if not owner or not owner.get("root"):
        return _cmd_instance(cfg, args)
    with _core().project_lock(owner["root"]):
        current = _core().registry_find_instance(args.name)
        if not current or current.get("root") != owner["root"]:
            die("instance ownership changed; retry after checking status")
        return _cmd_instance(cfg, args)


def _cmd_instance(cfg, args) -> None:
    """List or change a sandbox instance lifecycle.

    ``./sb instance list`` is a discoverable singular alias for the
    registry-wide ``./sb instances`` inventory. Lifecycle actions remain
    explicit and operate on one named instance.

    `./sb instance delete <name>` stops the stack, removes the volume, deletes
    runtime/wp-<name>/, removes the block from sandbox.local.yml, drops the
    registry mapping, and removes per-instance state. Refuses to delete `main`.

    Per-project model: instances are CREATED by `./sb init` / `./sb ensure` in a
    plugin dir (keyed to the project root) — not by name here.
    """
    action = args.action
    name = args.name
    if getattr(args, "dry_run", False) and action != "delete":
        die("--dry-run is only available with `instance delete`")

    if action == "list":
        # Keep the discoverable singular spelling as a compatibility alias for
        # the registry-wide `instances` inventory.  It must not resolve or
        # mutate a cwd-selected instance before listing.
        cmd_instances(cfg, args)
        return
    if not name:
        die(f"instance name is required for {action}")

    remote_name = getattr(args, "remote", None)
    if remote_name and not getattr(args, "local", False):
        if action != "delete":
            die("remote instance control currently supports only delete")
        from sandbox.core import _remote as remote_runtime
        entry = remote_runtime.get_remote(remote_name)
        if not entry or not entry.get("provisioned"):
            die(f"remote '{remote_name}' is not registered and provisioned")
        if getattr(args, "dry_run", False):
            try:
                remote_runtime.validate_remote_delete_name(name)
            except ValueError as exc:
                die(str(exc))
            # Validates the conditional arguments as the real delete would,
            # then stops: nothing is sent to the remote.
            _creation_context_argument(args)
            _emit_delete_preview(args, {
                "target": "remote", "remote": remote_name, "kind": "remote",
                "would_remove": {"remote_instance": name,
                                 "note": "the remote resolves and checks the instance at delete time"}})
            return
        if not args.yes:
            die("remote instance deletion requires --yes")
        try:
            remote_runtime.delete_remote_instance(entry, name,
                creation_context=_creation_context_argument(args),
                expected_incarnation=getattr(args, 'expected_incarnation', None))
        except (RuntimeError, ValueError) as exc:
            die(str(exc))
        ok(f"Remote instance '{name}' deleted from '{remote_name}'.")
        return

    if action in {"suspend", "resume"}:
        owner = _core().registry_find_instance(name)
        if not owner or not owner.get("root"):
            die(f"unknown instance '{name}'")
        result = runtime_service(cfg).invoke(OperationRequest(
            owner["root"], action, label=owner.get("label", "default"),
        ))
        if isinstance(result, OperationError):
            die(result.message)
        data = dict(result.data)
        if not result.ok:
            detail = data.get("error") if isinstance(data.get("error"), Mapping) else {}
            die(str(detail.get("message") or f"could not {action} instance '{name}'"))
        state = data.get("lifecycleState") or ("ready" if action == "resume" else "asleep")
        verb = "resumed" if action == "resume" else "suspended"
        ok(f"Instance '{name}' {verb} ({state}).")
        return

    if action != "delete":
        die("unsupported instance action")
    # With --json only the result goes to stdout.
    prompt_stream = sys.stderr if getattr(args, "json", False) else None

    owner = _core().registry_find_instance(name)
    context = _creation_context_argument(args)
    expected = getattr(args, 'expected_incarnation', None)
    if context is not None or expected is not None:
        from sandbox.server_config.creation_requests import lookup_creation_receipt
        if (context is None or not isinstance(expected, str)
                or re.fullmatch(r'inc_[0-9a-f]{32}', expected) is None):
            die('conditional_instance_delete_requires_context_and_incarnation')
        proof = lookup_creation_receipt(owner, context, expected)
        receipt = proof.get('creation_receipt') or {}
        if (not proof.get('ok') or not owner
                or receipt.get('instance_id') != name
                or receipt.get('label') != owner.get('label')
                or receipt.get('completion') != 'succeeded'
                or receipt.get('relation') != 'created'):
            die('conditional_instance_delete_owner_mismatch')
        from sandbox.config.facade import project_identity
        from sandbox.server_config.models import creation_digest
        identity = project_identity({'root': owner['root']}, label=owner['label'])
        if (context['project_identity'] != identity['identity']
                or context['project_root_digest'] != creation_digest(str(Path(owner['root']).resolve()))):
            die('conditional_instance_delete_owner_mismatch')
    dry_run = getattr(args, "dry_run", False)
    registry_entry = bool(owner and owner.get("root"))
    if owner and owner.get("runtime_mode") == "managed_native":
        if dry_run:
            _emit_delete_preview(args, _local_delete_preview(owner, "managed_native", {
                "native_runtime": name, "registry_entry": registry_entry}))
            return
        if not _cleanup_native_owner(cfg, owner):
            return
        _core().registry_remove(owner["root"], label=owner.get("label"))
        info(f"deregistered '{name}' after complete native cleanup")
        _refresh_caddy_routes_after_instance_delete()
        ok(f"Native instance '{name}' deleted.")
        return

    from sandbox.runtimes.rexenv.composition import is_rexenv_record
    if owner and is_rexenv_record(owner):
        binding = owner.get("rexenv") if isinstance(owner.get("rexenv"), Mapping) else {}
        # RexEnv deletes the docroot it created with the site.
        docroot = binding.get("docroot")
        if dry_run:
            _emit_delete_preview(args, _local_delete_preview(owner, "rexenv", {
                "rexenv_site": binding.get("native_name"), "wp_dir": docroot,
                "registry_entry": registry_entry}))
            return
        if not args.yes:
            print(f"\n  This deletes RexEnv site {binding.get('native_name') or '(not created)'}, "
                  f"its database and its docroot {docroot or '(none)'}.\n", file=prompt_stream)
            if ask_confirmation(f"  Type the instance name '{name}' to confirm: ",
                                stream=prompt_stream).strip() != name:
                info("cancelled")
                return
        # Straight to the backend by the record: a changed or deleted project
        # directory must not strand the site.
        from sandbox.application.context import rexenv_backend
        from sandbox.project_registry.lifecycle import project_writer
        with project_writer(owner["root"]):
            result = rexenv_backend().invoke(OperationRequest(
                owner["root"], "destroy", label=owner.get("label", "default"),
            ))
        if not result.ok:
            reason = result.data.get("reason") if isinstance(result.data.get("reason"), Mapping) else {}
            die(f"could not delete RexEnv instance '{name}': "
                f"{reason.get('code') or result.data.get('state')}: {reason.get('message') or ''}")
        # A record reserved by a create that never got a binding has no site to
        # delete, so the backend leaves it; it is removed here.
        _core().registry_remove(owner["root"], label=owner.get("label", "default"))
        # Per-instance state a later instance could inherit under the same name.
        shutil.rmtree(snapshots_dir(name), ignore_errors=True)
        for path in (focus_file(name), active_project_file(name)):
            path.unlink(missing_ok=True)
        ok(f"RexEnv instance '{name}' deleted.")
        return

    if owner and owner.get("kind") == "compose":
        if dry_run:
            _emit_delete_preview(args, _local_delete_preview(owner, "compose", {
                "compose_stack": name, "routes": True, "project_volumes": "kept"}))
            return
        _cleanup_instance_routes(cfg, owner)
        result = runtime_service(cfg).invoke(OperationRequest(
            owner["root"], "destroy", label=owner.get("label", "default"),
        ))
        if isinstance(result, OperationError):
            die(result.message)
        _refresh_caddy_routes_after_instance_delete()
        ok(f"Generic instance '{name}' deleted without removing project volumes.")
        return

    if not re.match(r"^[a-z0-9][a-z0-9_-]{0,30}$", name or ""):
        die("instance name must be lowercase, start with [a-z0-9], "
            "and contain only [a-z0-9_-] (max 31 chars)")

    # delete
    instances = resolve_instances(cfg)
    if name not in instances:
        die(f"unknown instance '{name}'. Defined: "
            f"{', '.join(instances.keys())}")

    if dry_run:
        herd = instances[name].get("server") == "herd"
        paths = [wp_dir(name), snapshots_dir(name), RUNTIME_DIR / "herd-shims" / name,
                 focus_file(name), active_project_file(name), compose_file(name)]
        local = _local_yaml()
        _emit_delete_preview(args, _local_delete_preview(owner, "herd" if herd else "docker", {
            "runtime": ("herd databases, isolation and link" if herd
                        else "containers and the DB volume (compose down -v)"),
            "paths": [str(path) for path in paths if path.exists()],
            "config_block": (f"instances.{name} in {CONFIG_LOCAL.name}"
                             if name in (local.get("instances") or {}) else None),
            "registry_entry": registry_entry, "routes": True}))
        return

    if not args.yes:
        print("\n  This will:\n"
              f"    • stop + remove all containers for instance '{name}'\n"
              "    • delete the DB volume\n"
              f"    • delete runtime/wp-{name}/ and runtime/snapshots/{name}/\n"
              f"    • remove instances.{name} from sandbox.local.yml\n"
              f"    • delete .focus.{name} / .active-project.{name}\n", file=prompt_stream)
        ans = ask_confirmation(f"  Type the instance name '{name}' to confirm: ",
                               stream=prompt_stream).strip()
        if ans != name:
            info("cancelled")
            return

    # Resolver and ingress routes are keyed by registered project identity. Reconcile them
    # before stopping the runtime or deleting local/registry identity; an
    # incomplete result is durably retained by DomainRepository and can be
    # retried independently after the instance itself is gone.
    owner = _core().registry_find_instance(name)
    _cleanup_instance_routes(cfg, owner)

    # 1. Stop + remove the runtime. Docker: containers + volume. Herd: drop
    #    the host DBs (while wp-config still exists), then unsecure + unlink.
    args.resolved_instance = name
    if instances[name].get("server") == "herd":
        info(f"herd teardown for '{name}': dropping DBs + unlink + unsecure")
        wpcli(["db", "query",
               f"DROP DATABASE IF EXISTS {_herd_tests_db(name)}"],
              instance=name, check=False, capture=True)
        wpcli(["db", "drop", "--yes"], instance=name, check=False, capture=True)
        # Drop the PHP isolation entry so a stale row doesn't linger in
        # `herd isolated` after the site is gone.
        _herd("unisolate", "--site", name)
        _cleanup_herd_route(name, wp_dir(name) if wp_dir(name).exists() else None)
    else:
        info(f"stopping + removing containers + volume for '{name}'")
        compose("down", "-v", instance=name, check=True)

    # 2. Remove WP install dir + snapshots (+ MCP pinned-PHP shims, if any)
    leftover = []
    for path in (wp_dir(name), snapshots_dir(name),
                 RUNTIME_DIR / "herd-shims" / name):
        if path.exists():
            info(f"removing {path}")
            # Only the docroot may fall back to sudo: it is www-data's.
            sudo_name = name if path == wp_dir(name) else None
            if not _remove_instance_tree(path, sudo_name=sudo_name):
                leftover.append(str(path))

    # 3. Remove state files
    for path in (focus_file(name), active_project_file(name)):
        if path.exists():
            info(f"removing {path}")
            path.unlink()

    # 4. Remove compose file
    cf = compose_file(name)
    if cf.exists():
        cf.unlink()

    # 5. Remove block from sandbox.local.yml (only — never touch sandbox.yml)
    local = _local_yaml()
    if name in (local.get("instances") or {}):
        del local["instances"][name]
        if not local["instances"]:
            del local["instances"]
        _write_local_yaml(local)
        info(f"removed instances.{name} from {CONFIG_LOCAL.name}")

    # 5b. Drop the project→instance mapping from the registry (the source of
    #     truth for per-directory instances), else `ensure_instance` for that
    #     project would later find a stale "ready" record pointing at a
    #     now-deleted stack.
    sc = _core()
    owner = sc.registry_find_instance(name)
    if owner and owner.get("root"):
        sc.registry_remove(owner["root"], label=owner.get("label"))
        info(f"deregistered '{name}' from the instance registry")

    # Caddy's aggregate config is derived from the registry rather than an
    # instance-owned file receipt. Rebuild it only after identity removal, and
    # hot-reload only when the shared proxy is already running.
    _refresh_caddy_routes_after_instance_delete()

    if leftover:
        die(f"instance '{name}' is deleted, but Sandbox could not remove "
            f"{', '.join(leftover)}. Remove them as their owner, for example "
            f"`sudo rm -rf -- {' '.join(leftover)}`.")
    ok(f"Instance '{name}' deleted.")


_SUDO_INSTANCE_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,30}")


def _sudo_removable_wp_dir(path: Path, name: str | None) -> str | None:
    """The path sudo may remove for instance ``name``, or None.

    Only a registered instance's own docroot qualifies: written with no
    ``..`` and no symlink in any component (it equals its realpath), directly
    inside the runtime folder, named exactly ``wp-<name>``, a real directory,
    and never the runtime folder itself.
    """
    if not name or not _SUDO_INSTANCE_NAME.fullmatch(name):
        return None
    candidate = str(path)
    runtime = str(RUNTIME_DIR)
    if (not os.path.isabs(candidate) or ".." in Path(candidate).parts
            or os.path.realpath(candidate) != candidate
            or os.path.realpath(runtime) != runtime):
        return None
    if candidate == runtime or os.path.dirname(candidate) != runtime \
            or os.path.basename(candidate) != f"wp-{name}":
        return None
    try:
        info = os.lstat(candidate)
    except OSError:
        return None
    return candidate if stat.S_ISDIR(info.st_mode) else None


def _remove_instance_tree(path: Path, *, sudo_name: str | None = None) -> bool:
    """Remove an instance's own directory; True when it is gone.

    On Linux the WordPress image writes the docroot as www-data, so the
    Sandbox user cannot unlink it. For ``wp-<sudo_name>`` only, and only when
    ``_sudo_removable_wp_dir`` accepts the path, it is then removed with
    non-interactive sudo, as ``_ensure_muplugins_dir`` repairs ownership; a
    host that needs a password for sudo gets False, never a prompt.
    """
    try:
        shutil.rmtree(path)
    except OSError:
        pass
    if not os.path.lexists(path):
        return True
    target = _sudo_removable_wp_dir(path, sudo_name)
    if target is not None and sys.platform.startswith("linux") and shutil.which("sudo"):
        try:
            # timeout inside sudo: killing sudo would leave a root rm running.
            subprocess.run(["sudo", "-n", "timeout", "-k", "1", "120",
                            "rm", "-rf", "--one-file-system", "--", target],
                           capture_output=True, text=True, timeout=130,
                           check=False, start_new_session=True)
        except (OSError, subprocess.TimeoutExpired):
            pass
    return not os.path.lexists(path)


def cmd_instances(cfg, args) -> None:
    """List defined instances + their status and ports. --project-dir filters
    to one project root — useful once a root owns more than one labelled
    instance (multi-instance-per-root)."""
    remote_name = getattr(args, "remote", None)
    if remote_name and not getattr(args, "local", False):
        from sandbox.core import _remote as remote_runtime
        entry = remote_runtime.get_remote(remote_name)
        if not entry or not entry.get("provisioned"):
            die(f"remote '{remote_name}' is not registered and provisioned")
        try:
            rows = remote_runtime.list_remote_instances(entry)
        except RuntimeError as exc:
            die(str(exc))
        if getattr(args, "json", False):
            print(json.dumps({"ok": True, "remote": remote_name, "instances": rows}))
        else:
            print(f"Remote instances on '{remote_name}':")
            for row in rows:
                print(
                    f"  {row.get('name', '?')}  label={row.get('label', 'default')} "
                    f"status={row.get('status', 'unknown')}  url={row.get('url', '')}"
                )
        return

    # The global inventory is a registry view.  Runtime probing belongs to
    # explicit lifecycle/status commands; keeping it out here makes this
    # read-only command bounded even when Docker or local proxy DNS is down.
    rows = collect_instance_rows(cfg, probe_runtime=False)
    project_dir = getattr(args, "project_dir", None)
    if project_dir:
        sc = _core()
        try:
            root = str(sc.find_project_root(project_dir))
        except Exception as e:
            die(f"invalid --project-dir {project_dir!r}: {e}")
        owned = {e["instance"] for e in sc.registry_list_for_root(root)}
        rows = [r for r in rows if r["name"] in owned]
    if getattr(args, "json", False):
        # Inventory is observational and may be retained in durable job output.
        # Autologin URLs contain bearer-equivalent query tokens and are not
        # required to identify or operate an instance.
        public_rows = [
            {key: value for key, value in row.items() if key != "login_url"}
            for row in rows
        ]
        print(json.dumps({"ok": True, "instances": public_rows}))
        return
    print()
    print(f"  {'STATUS':<10} {'NAME':<10} {'LABEL':<10} {'URL':<26} {'SERVER':<10} "
          f"{'MCP SERVER':<18} {'PROJECT':<12} FOCUS")
    for r in rows:
        running = r.get("running")
        status = ("● running" if running else
                  "? unknown" if running is None else "○ stopped")
        print(f"  {status:<10} {r['name']:<10} {r['label']:<10} {r['url']:<26} {r['server']:<10} "
              f"{r['mcp_server']:<18} {r['project']:<12} {r['focus']}")
    print()
    print(f"  Claude tools per instance: mcp__<MCP SERVER>__*  "
          f"(e.g. mcp__sandbox__focus_get)")
    print()

register({
    'ensure': cmd_ensure,
    'instances': cmd_instances,
    'instance': cmd_instance,
    'focus': cmd_focus,
})

register_specs((CommandSpec(
    name="init",
    handler=cmd_init,
    owner=__name__,
    order=0,
    configure=configure_init_parser,
    scope="project",
    predispatch_policy=generic_init_predispatch_policy,
    help=("Initialize a project descriptor; explicit generic --type is "
          "review-only (run sb ensure next)"),
),))


def cmd_creation_url(cfg, args):
    """Covered URL writer; invoked before unrelated compatibility writers."""
    from sandbox.core._instances import mutate_creation_url
    try:
        raw = getattr(args, 'creation_url_json', None)
        if not isinstance(raw, str) or len(raw.encode()) > 4096:
            raise ValueError('creation_context_invalid')
        payload = json.loads(raw)
        if not isinstance(payload, dict) or set(payload) != {'instance_id', 'url'}:
            raise ValueError('creation_context_invalid')
        context = _creation_context_argument(args)
        if context is None:
            raise ValueError('creation_context_required')
        result = mutate_creation_url(getattr(args, 'project_dir', None) or os.getcwd(),
            label=getattr(args, 'label', None) or 'default', creation_context=context,
            expected_incarnation=getattr(args, 'expected_incarnation', None), **payload)
        print(json.dumps(result, sort_keys=True))
        if result['result_code'] != 'remote_instance_url_verified':
            raise SystemExit(1)
    except (ValueError, OSError) as exc:
        print(json.dumps({'ok': False, 'schema_version': 1,
                          'error': {'code': getattr(exc, 'code', 'creation_context_invalid')}}))
        raise SystemExit(1)
