from __future__ import annotations
import json
import hashlib
import ipaddress
import os
import re
import shlex
import socket
import subprocess
import sys
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path

from sandbox.core import *  # noqa: F401,F403
from sandbox.core._paths import RUNTIME_DIR
from sandbox.registry import register
import sandbox.core._remote as sr
import sandbox.core._proplugins as pro
from sandbox.cli_errors import Refusal
from sandbox.services.redaction import redact_text
from sandbox.remote_runtime import tailnet_ssh
from sandbox.remote_runtime.tailnet_ssh import REFUSALS


# See docs/remote-hosting.md and specs/014-remote-vps-hosting/ for the full design
# this module implements. `./sb remote add/list/provision/up/down/remove` registers
# and manages a remote VPS target that sandbox can provision and deploy to
# (docs/remote-hosting-prd.md §0's resolved design). Machine-level bookkeeping only
# -- which instances a remote actually has live entirely in THAT VPS's own
# independent registry, never here (see _remote.py's module docstring).

_PROVISION_LOG_SCHEMA_VERSION = 1
_PROVISION_LOG_EVENT_LIMIT = 32
_PROVISION_LOG_DETAIL_LIMIT = 1_000
_RUNTIME_SOURCE_PACKAGE_TIMEOUT = 300
_RUNTIME_SOURCE_UPLOAD_TIMEOUT_DEFAULT = 300
_RUNTIME_SOURCE_UPLOAD_TIMEOUT_MAX = 7200
# Paths kept out of the runtime source archive (for example, symlinks that
# point outside the repository). Empty since the Spec Kit skills were removed.
_RUNTIME_SOURCE_ARCHIVE_EXCLUDES: tuple[str, ...] = ()


_RUNTIME_SOURCE_EXTRACTION_PROGRAM = r'''import os,pathlib,posixpath,sys,tarfile
archive=pathlib.Path(sys.argv[1]); root=pathlib.Path(sys.argv[2]).resolve()
with tarfile.open(archive,'r:*') as bundle:
 members=bundle.getmembers()
 if len(members)>100000: raise SystemExit(74)
 names={}; links=set()
 for member in members:
  name=pathlib.PurePosixPath(member.name)
  canonical=posixpath.normpath(member.name)
  if name.is_absolute() or '..' in name.parts or canonical in ('','.','..') or canonical.startswith('../') or canonical in names or member.isdev() or member.isfifo(): raise SystemExit(74)
  names[canonical]=member
  if member.issym() or member.islnk(): links.add(canonical)
 for name,member in names.items():
  if any(str(parent) in links for parent in pathlib.PurePosixPath(name).parents): raise SystemExit(74)
  if not (member.issym() or member.islnk()): continue
  raw=pathlib.PurePosixPath(member.linkname)
  target=posixpath.normpath(posixpath.join(posixpath.dirname(name),member.linkname)) if member.issym() else posixpath.normpath(member.linkname)
  if raw.is_absolute() or target in ('','..') or target.startswith('../'): raise SystemExit(74)
  target_path=pathlib.PurePosixPath(target)
  if target in links or any(str(parent) in links for parent in target_path.parents): raise SystemExit(74)
  if member.islnk():
   target_member=names.get(target)
   if target_member is None or not target_member.isfile() or target_member.issym() or target_member.islnk(): raise SystemExit(74)
   member.linkname=target
 bundle.extractall(root)
for path in sorted(root.rglob('*')):
 if path.is_symlink(): continue
 fd=os.open(path,os.O_RDONLY|(os.O_DIRECTORY if path.is_dir() else 0))
 try: os.fsync(fd)
 finally: os.close(fd)
fd=os.open(root,os.O_RDONLY|os.O_DIRECTORY)
try: os.fsync(fd)
finally: os.close(fd)'''


class RemoteRuntimeSourceTimeout(RuntimeError):
    """The bounded runtime-source package or upload did not finish."""

    code = "remote_runtime_source_timeout"


class RemoteRuntimeSourceIndeterminate(RuntimeError):
    """A staged source may have published without durable cleanup proof."""

    code = "remote_runtime_source_indeterminate"


_RUNTIME_SOURCE_PUBLISH_PROGRAM = r'''import ctypes,errno,os,stat,sys
source,target=sys.argv[1:]; parent=os.path.dirname(target); libc=ctypes.CDLL(None,use_errno=True)
sfd=os.open(source,os.O_RDONLY|os.O_DIRECTORY); identity=os.fstat(sfd); os.fsync(sfd); os.close(sfd)
if libc.renameat2(-100,os.fsencode(source),-100,os.fsencode(target),1)!=0:
 error=ctypes.get_errno(); raise OSError(error,os.strerror(error),target)
try:
 pfd=os.open(parent,os.O_RDONLY|os.O_DIRECTORY)
 try: os.fsync(pfd)
 finally: os.close(pfd)
except BaseException:
 try:
  current=os.lstat(target)
  if not stat.S_ISDIR(current.st_mode) or (current.st_dev,current.st_ino)!=(identity.st_dev,identity.st_ino) or current.st_uid!=os.geteuid() or stat.S_IMODE(current.st_mode)!=0o700: raise SystemExit(75)
  if libc.renameat2(-100,os.fsencode(target),-100,os.fsencode(source),1)!=0: raise SystemExit(75)
  pfd=os.open(parent,os.O_RDONLY|os.O_DIRECTORY)
  try: os.fsync(pfd)
  finally: os.close(pfd)
 except SystemExit: raise
 except BaseException: raise SystemExit(75)
 raise SystemExit(74)'''


_RUNTIME_SOURCE_CLEANUP_PROGRAM = r'''import os,shutil,stat,sys
source,stage,expected=sys.argv[1:]
try:
 dev,ino=(int(value) for value in expected.split(':',1))
 current=os.lstat(source)
 if os.path.lexists(stage) or not stat.S_ISDIR(current.st_mode) or (current.st_dev,current.st_ino)!=(dev,ino) or current.st_uid!=os.geteuid() or stat.S_IMODE(current.st_mode)!=0o700: raise SystemExit(75)
 shutil.rmtree(source)
 if os.path.lexists(source): raise SystemExit(75)
 fd=os.open(os.path.dirname(source),os.O_RDONLY|os.O_DIRECTORY)
 try: os.fsync(fd)
 finally: os.close(fd)
except SystemExit: raise
except BaseException: raise SystemExit(75)'''


def _local_git_revision() -> str:
    """Resolve the controller checkout SHA before a remote bootstrap.

    Runtime source archives intentionally exclude ``.git``. Pass the exact
    controller identity to the bootstrap so helper manifests remain bound to
    the uploaded source instead of assuming the remote archive is a checkout.
    """
    clean_env = {key: value for key, value in os.environ.items()
                 if not key.startswith("GIT_")}
    try:
        result = subprocess.run(
            ("git", "-C", str(ROOT), "rev-parse", "--verify", "HEAD"),
            capture_output=True, text=True, timeout=10, check=False,
            env=clean_env,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError("could not resolve the local Sandbox revision") from exc
    raw = result.stdout
    revision = raw.decode(errors="replace").strip() if isinstance(raw, bytes) else str(raw).strip()
    if result.returncode != 0 or not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise RuntimeError("local Sandbox revision is unavailable or invalid")
    return revision


def _provision_log_root(name: str) -> Path:
    """Return the owner-only per-user journal directory for one safe remote name."""
    return Path(RUNTIME_DIR) / "remote-provision" / sr.validate_remote_name(name)


def _provision_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _write_provision_log(log: dict) -> None:
    """Atomically persist bounded, secret-redacted provision milestones."""
    name = sr.validate_remote_name(str(log["remote"]))
    log_id = str(log["log_id"])
    if not re.fullmatch(r"[a-f0-9]{32}", log_id):
        raise ValueError("provision log id is invalid")
    root = _provision_log_root(name)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    root.chmod(0o700)
    target = root / f"{log_id}.json"
    fd, temporary = tempfile.mkstemp(prefix=f".{log_id}.", suffix=".tmp", dir=root)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(log, handle, sort_keys=True, separators=(",", ":"))
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _record_provision_event(log: dict, stage: str, *, status: str | None = None,
                            detail: str | None = None) -> None:
    """Append one durable, secret-safe milestone before returning control."""
    if not isinstance(stage, str) or not stage:
        raise ValueError("provision log stage is invalid")
    if status is not None:
        log["status"] = status
    event = {"at": _provision_now(), "stage": stage}
    if detail:
        event["detail"] = redact_text(detail)[:_PROVISION_LOG_DETAIL_LIMIT]
    events = log.setdefault("events", [])
    if not isinstance(events, list):
        raise ValueError("provision log events are invalid")
    events.append(event)
    del events[:-_PROVISION_LOG_EVENT_LIMIT]
    log["updated_at"] = event["at"]
    _write_provision_log(log)


def _new_provision_log(name: str, control_transport: str) -> dict:
    now = _provision_now()
    log = {
        "schema_version": _PROVISION_LOG_SCHEMA_VERSION,
        "log_id": uuid.uuid4().hex,
        "remote": sr.validate_remote_name(name),
        "control_transport": control_transport,
        "status": "in_progress",
        "started_at": now,
        "updated_at": now,
        "events": [],
    }
    _record_provision_event(log, "started")
    return log


def _provision_log_summary(log: dict | None) -> dict | None:
    """Return only public recovery metadata; journal events stay machine-local."""
    if not isinstance(log, dict):
        return None
    log_id = log.get("log_id")
    status = log.get("status")
    if (not isinstance(log_id, str) or not re.fullmatch(r"[a-f0-9]{32}", log_id)
            or status not in {"in_progress", "complete", "failed", "interrupted"}):
        return None
    return {"log_id": log_id, "status": status, "updated_at": log.get("updated_at")}


def _latest_provision_log(name: str) -> dict | None:
    root = _provision_log_root(name)
    try:
        candidates = sorted(root.glob("[0-9a-f]" * 32 + ".json"), key=lambda path: path.stat().st_mtime)
    except OSError:
        return None
    if not candidates:
        return None
    try:
        value = json.loads(candidates[-1].read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None

def cmd_remote(cfg, args) -> None:
    """`./sb remote <add|list|provision|up|down|remove|set-origin|docker-pool|domains> [name] [ssh_url] [--json]`
    -- register and manage remote VPS targets. See docs/remote-hosting.md."""
    if _arg_true(args, 'tailnet_only') and (
            getattr(args, 'action', None) != 'service' or getattr(args, 'name', None) != 'refresh'):
        die('--tailnet-only requires remote service refresh; no registration changed')
    action = args.action
    as_json = bool(getattr(args, "json", False))
    dispatch = {
        "add": _cmd_add,
        "list": _cmd_list,
        "provision": _cmd_provision,
        "up": _cmd_up,
        "down": _cmd_down,
        "remove": _cmd_remove,
        "set-origin": _cmd_set_origin,
        "set-storage-floor": _cmd_set_storage_floor,
        "set-panel": _cmd_set_panel,
        "rebind-host": _cmd_rebind_host,
        "join": _cmd_join,
        "tailnet-access": _cmd_tailnet_access,
        "tailscale-ssh": _cmd_tailscale_ssh,
        "docker-pool": _cmd_docker_pool,
        "domains": _cmd_domains,
        "service": _cmd_service,
        "plugins": _cmd_plugins,
        "ssh": _cmd_ssh,
        "edge": _cmd_edge,
        "pin": _cmd_pin,
        "network-range": _cmd_network_range,
        "readiness": _cmd_readiness,
        "coverage": _cmd_coverage,
        "materialization": _cmd_materialization,
    }
    try:
        dispatch[action](args, as_json)
    except TimeoutError as exc:
        if str(exc) != "remote_registration_busy":
            raise
        # Another process (usually a running `sb host apply`) holds the
        # remote registration lock past the wait budget.
        holder = getattr(exc, "holder", None)
        message = "another Sandbox command holds this remote's registration"
        if isinstance(holder, dict):
            message += (f" (pid {holder.get('pid')}, {holder.get('command') or 'unknown command'},"
                        f" since {holder.get('started_at') or 'unknown'})")
        hint = ("retry after it finishes; check running work with "
                "`./sb job-status --json`")
        if as_json:
            error = {"code": "remote_registration_busy", "message": message, "hint": hint}
            if isinstance(holder, dict):
                error["holder"] = holder
            print(json.dumps({"ok": False, "error": error}))
            raise SystemExit(1)
        die(f"remote_registration_busy: {message}; {hint}")


SSH_COMMAND_MAX_CHARS = 4096


def _cmd_ssh(args, as_json: bool) -> None:
    """Explicit operator escape hatch. Internal workflows must never call it."""
    name = _require_name(args)
    command = _arg_str(args, "command")
    if not command:
        die("usage: ./sb remote ssh <name> --command <command>")
    if not _arg_true(args, "confirm"):
        die("direct SSH requires --confirm")
    reason = _arg_str(args, "reason")
    if not reason:
        die("direct SSH requires --reason <text>")
    if "\x00" in command:
        die("direct SSH command is invalid: it contains a NUL byte")
    if len(command) > SSH_COMMAND_MAX_CHARS:
        size = len(command.encode("utf-8", errors="surrogatepass"))
        message = (f"direct SSH command is too long: {len(command)} characters "
                   f"({size} bytes); the limit is {SSH_COMMAND_MAX_CHARS} characters")
        hint = ("put the commands in a script on the remote and run that script, "
                "or submit the work as a durable job")
        if as_json:
            print(json.dumps({"ok": False, "error": {
                "code": "ssh_command_too_long", "message": message, "hint": hint,
                "limit_chars": SSH_COMMAND_MAX_CHARS, "length_chars": len(command),
                "length_bytes": size}}))
            raise SystemExit(1)
        die(f"ssh_command_too_long: {message}; {hint}")
    if len(reason) > 256 or "\x00" in reason:
        die("direct SSH reason is invalid or too long")
    entry = sr.get_remote(name)
    if not entry:
        die(f"no remote named '{name}'")
    try:
        result = sr.ssh_process(entry, command, timeout=3600)
    except (RuntimeError, ValueError, subprocess.SubprocessError, OSError) as exc:
        die(f"direct SSH command failed: {sr.redact_ssh_connection(str(exc), entry)}")
    stdout = result.stdout.decode(errors="replace") if isinstance(result.stdout, bytes) else str(result.stdout or "")
    stderr = result.stderr.decode(errors="replace") if isinstance(result.stderr, bytes) else str(result.stderr or "")
    if as_json:
        print(json.dumps({"ok": result.returncode == 0, "name": name,
                          "exit_code": int(result.returncode),
                          "stdout": stdout, "stderr": stderr}))
    else:
        if stdout:
            sys.stdout.write(stdout)
        if stderr:
            sys.stderr.write(stderr)
    if result.returncode != 0:
        raise SystemExit(int(result.returncode))


def _cmd_plugins(args, as_json: bool) -> None:
    """`./sb remote plugins <name> [--force] [--dry-run]` -- mirror the local
    pro-plugin store onto the host and register its slugs in the REMOTE
    user-global catalog, so every instance there offers them on demand."""
    name = _require_name(args)
    entry = sr.get_remote(name)
    if not entry:
        die(f"no remote named '{name}'")
    try:
        data = pro.sync(entry, name, cfg=load_config(),
                        force=bool(getattr(args, "force", False)),
                        dry_run=bool(getattr(args, "dry_run", False)))
    except (RuntimeError, ValueError, subprocess.SubprocessError, OSError) as exc:
        data = {"ok": False, "error": sr.redact_ssh_connection(str(exc), entry)}
    if as_json:
        print(json.dumps(data, sort_keys=True))
        if not data.get("ok"):
            raise SystemExit(1)
        return
    if not data.get("ok"):
        die(data.get("error", "pro-plugin mirror failed"))
    if data.get("skipped") == "no_local_store":
        print("no local pro-plugin store — set `defaults.pro_plugins_home` to enable")
        return
    if data.get("skipped") == "empty_store":
        print(f"no plugin directories in {data['store']} — nothing to mirror")
        return
    if data.get("skipped") == "dry_run":
        verb = "would push" if data.get("would_push") else "unchanged, would skip"
        print(f"{verb}: {len(data['slugs'])} plugin(s), "
              f"{data['bytes'] // (1024 * 1024)} MiB -> {data['remote_store']}")
        print("  " + ", ".join(data["slugs"]))
        return
    if data.get("skipped") == "unchanged":
        ok(f"{name} already mirrors this store ({len(data['slugs'])} plugin(s))")
        return
    ok(f"mirrored {len(data['slugs'])} pro plugin(s) to {data['remote_store']}")
    print(f"  catalog: {data.get('catalog')}")
    print("  on-demand: " + ", ".join(data.get("registered") or []))
    if data.get("unregistered"):
        print("  removed: " + ", ".join(data["unregistered"]))
    if data.get("conflicts"):
        print("  left alone (host configures these itself): "
              + ", ".join(data["conflicts"]))


def _cmd_domains(args, as_json: bool) -> None:
    name = _require_name(args)
    entry = sr.get_remote(name)
    if not entry:
        die(f"no remote named '{name}'")
    try:
        data = sr.remote_domain_inventory(entry)
    except (RuntimeError, ValueError, subprocess.SubprocessError, OSError) as exc:
        data = {"ok": False, "code": "remote_domain_inventory_failed",
                "message": sr.redact_ssh_connection(str(exc), entry)}
    if data.get("ok"):
        _add_front_door_domains(data, entry)
    if as_json:
        print(json.dumps(data, sort_keys=True))
        if not data.get("ok"): raise SystemExit(1)
        return
    if not data.get("ok"):
        die(data.get("message", "remote domain inventory failed"))
    for item in data["domains"]:
        owners = ", ".join(item["owners"]) or "unattributed"
        print(f"{item['domain']}  ({owners})")


def _add_front_door_domains(data: dict, entry: dict) -> None:
    """Add Sandbox nginx routes to the inventory; Caddy remotes are unchanged."""
    from sandbox.hosting.front_door import FrontDoorError, front_door_mode
    from sandbox.hosting.front_door import nginx as nginx_edge
    try:
        if front_door_mode(entry) == "caddy":
            return
        report = nginx_edge.status(entry)
    except (FrontDoorError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
        data["front_door"] = {"mode": entry.get("front_door"), "error":
                              sr.redact_ssh_connection(str(exc), entry)[:300]}
        return
    rows = {item["domain"]: item for item in data["domains"]}
    for route in report["routes"]:
        owner = route["file"].rsplit("/", 1)[-1].removesuffix(".conf")
        status = {True: "loaded", False: "not_loaded"}.get(route.get("loaded"), "unknown")
        for host in route.get("hostnames") or []:
            host = host.removeprefix("*.")
            item = rows.setdefault(host, {"domain": host, "owners": [], "sources": [], "statuses": []})
            for field, value in (("owners", owner), ("sources", "nginx_route"), ("statuses", status)):
                if value not in item[field]:
                    item[field] = sorted([*item[field], value])
    data["domains"] = [rows[key] for key in sorted(rows)]
    data["count"] = len(data["domains"])
    data["front_door"] = {"mode": "nginx", "config_valid": report["config_valid"],
                          "unloaded_routes": report["unloaded_routes"],
                          "conflicts": report["conflicts"],
                          "certificate_problems": report["certificate_problems"]}


def _docker_pool_hosted(name: str) -> list[list[str]]:
    """This remote's hosted targets as ``[project/environment, compose project]``."""
    hosted = []
    for key in hosting_state_keys():
        remote, _, target = key.partition("/")
        project, _, environment = target.partition("/")
        if remote == name and project and environment:
            hosted.append([target, f"sandbox-host-{project}-{environment}"])
    return sorted(hosted)


def _cmd_docker_pool(args, as_json: bool) -> None:
    name = _require_name(args)
    confirm = _arg_true(args, "confirm")
    recover_interrupted = _arg_true(args, "recover_interrupted")
    plan_digest = getattr(args, "plan_digest", None)
    if confirm and not recover_interrupted and not plan_digest:
        # Spec 063 FR-011: an apply is bound to the plan it confirms.
        message = ("--confirm needs --plan-digest D from `./sb remote docker-pool "
                   + name + " --json`; the plan lists what the restart affects")
        if as_json:
            print(json.dumps({"ok": False, "name": name, "status": "failed", "data": {},
                              "error": {"code": "docker_pool_plan_digest_required",
                                        "message": message}}, sort_keys=True))
            raise SystemExit(1)
        die("docker_pool_plan_digest_required: " + message)
    entry = sr.get_remote(name)
    if not entry:
        die(f"no remote named '{name}'")
    try:
        hosted = _docker_pool_hosted(name)
    except Exception:  # noqa: BLE001 - unreadable inventory fails closed
        hosted = None
    try:
        if hosted is None and not recover_interrupted:
            raise RuntimeError("hosting inventory is unreadable")
        data = sr.remote_docker_pool(
            entry, confirm=confirm, recover_interrupted=recover_interrupted,
            expected_running=getattr(args, "expected_running", None),
            expected_removed=getattr(args, "expected_removed", 0),
            recovery_since=getattr(args, "recovery_since", None),
            hosted=hosted or [], plan_digest=plan_digest,
            remote_name=name)
    except ValueError as exc:
        code = str(exc) if str(exc) == "docker_pool_plan_digest_required" else "docker_pool_unavailable"
        data = {"ok": False, "code": code,
                "message": sr.redact_ssh_connection(str(exc), entry)}
    except (RuntimeError, subprocess.SubprocessError, OSError) as exc:
        data = {"ok": False, "code": "docker_pool_unavailable",
                "message": sr.redact_ssh_connection(str(exc), entry)}
    payload = {
        "ok": data.get("ok") is True,
        "name": name,
        "status": data.get("status", "failed"),
        "data": data,
        "error": None if data.get("ok") is True else {
            "code": data.get("code", "docker_pool_failed"),
            "message": data.get("message", "remote Docker pool operation failed"),
        },
    }
    if as_json:
        print(json.dumps(payload, sort_keys=True))
        if not payload["ok"]:
            raise SystemExit(1)
        return
    if payload["ok"]:
        if data.get("requires_confirm") and data.get("plan_digest"):
            targets = ", ".join(data.get("hosted_targets") or []) or "none"
            print(f"'{name}' Docker pool update is planned; a restart affects hosted targets: "
                  f"{targets} and {data.get('other_running_containers')} other running "
                  "container(s)")
            print(f"  apply: ./sb remote docker-pool {name} --confirm "
                  f"--plan-digest {data['plan_digest']}")
            if data.get("no_restart_alternative"):
                print(f"  no-restart alternative: {data['no_restart_alternative']}")
        elif data.get("requires_confirm"):
            print(f"'{name}' Docker pool update is planned; re-run with --confirm")
        else:
            ok(f"'{name}' Docker address pools: {data.get('status')}")
        return
    die(f"{payload['error']['code']}: {payload['error']['message']}")


def _pin_listing(entry: dict) -> dict:
    """Pins for status and migrate plans; unavailable pins never fail them."""
    from sandbox.remote_runtime.pins import PINS_UNAVAILABLE, PinError, PinStore
    try:
        listed = PinStore(entry).list()
    except PinError:
        return {"pins": None, "pins_state": PINS_UNAVAILABLE}
    return {"pins": [pin.as_mapping() for pin in listed], "pins_state": "observed"}


def _active_jobs_listing(entry: dict, *, blocking: bool = False) -> dict:
    """Unfinished server-side jobs for a migrate plan; never fails the plan."""
    from sandbox.remote_runtime.pins import JOBS_GATE_UNAVAILABLE, PinError, list_active_jobs
    try:
        count, jobs = list_active_jobs(entry, blocking=blocking)
    except PinError:
        return {"state": JOBS_GATE_UNAVAILABLE, "count": None, "jobs": None}
    return {"state": "observed", "count": count, "jobs": jobs}


def _ignore_job_args(args) -> list[str]:
    values = getattr(args, "ignore_jobs", None) or []
    if not isinstance(values, (list, tuple)):
        return []
    bad = [v for v in values if not (isinstance(v, str) and re.fullmatch(r"[0-9a-f]{32}", v))]
    if bad:
        raise ValueError("--ignore-job takes a 32-hex job id")
    return sorted(set(values))


def _migrate_jobs_precheck(entry: dict, ignored=()) -> None:
    """Refuse a confirmed migrate before any upload while jobs are unfinished.

    A listing that cannot be read does not refuse here: the install gate makes
    the deciding check under the job admission lock and refuses on its own.
    """
    from sandbox.remote_runtime.pins import PinError, jobs_active_error, list_active_jobs
    try:
        count, jobs = list_active_jobs(entry, blocking=True)
    except PinError:
        return
    remaining = [job for job in jobs if job["job_id"] not in set(ignored)]
    count -= len(jobs) - len(remaining)
    if count:
        raise jobs_active_error(count, remaining)


def _break_pin_args(args) -> list[str]:
    values = getattr(args, "break_pins", None) or []
    return sorted({value for value in values if isinstance(value, str)})


def _migrate_pin_gate(entry: dict, args, target_revision: str | None) -> tuple[list, list]:
    """Spec 061 FR-015: pins a confirmed migrate would break, re-read now.

    Returns ``(would_break, acknowledged)``. Refuses before any write when a
    binding pin is not acknowledged with ``--break-pin HOLDER`` or when pins
    cannot be read.
    """
    from sandbox.remote_runtime.pins import PinError, PinStore
    try:
        listed = PinStore(entry).list()
    except PinError as exc:
        raise RuntimeError("remote_runtime_pins_unavailable") from exc
    would_break = [pin for pin in listed
                   if pin.binding() and pin.revision != target_revision]
    acknowledged = set(_break_pin_args(args))
    missing = [pin.holder for pin in would_break if pin.holder not in acknowledged]
    if missing:
        raise RuntimeError("remote_runtime_pins_unacknowledged: " + ", ".join(
            f"{pin.holder} ({pin.checkout_path}, expires {pin.expires_at})"
            for pin in would_break if pin.holder in missing)
            + "; pass --break-pin HOLDER for each to proceed")
    return would_break, [pin.holder for pin in would_break]


def _cmd_materialization(args, as_json: bool) -> None:
    """`sb remote materialization <inspect|reconcile> <name> --project-dir D [--operation-id OP]`.

    Reads the original sync's coordinator receipt; reconcile releases the lock
    only when that receipt is idle or complete, never reruns or removes by hand.
    """
    from sandbox.core.remote_materialization import RemoteMaterializationUnknown
    operation = getattr(args, "name", None)
    name = getattr(args, "ssh_url", None)
    if operation not in {"inspect", "reconcile"} or not name:
        die("usage: ./sb remote materialization <inspect|reconcile> <name> "
            "[--project-dir DIR] [--operation-id OPERATION_ID] [--json]")
    operation_id = getattr(args, "operation_id", None)
    if operation_id is not None and not re.fullmatch(r"[0-9a-f]{32}", operation_id):
        die("--operation-id must be the 32-hex operation id the sync reported")
    entry = sr.get_remote(name)
    if not entry:
        die(f"no remote named '{name}'")
    entry = {**entry, "_remote_name": name}
    try:
        base = sr.deploy_target_path(entry, Path(getattr(args, "project_dir", None) or os.getcwd()).resolve())
    except (RuntimeError, OSError, ValueError) as exc:
        die(f"remote '{name}' deploy path could not be resolved: {sr.redact_text(str(exc))[:200]}")
    recorded = sr.recorded_materialization_operations(entry)
    if operation_id is None:
        # Only this project's own deploy path; a path prefix would also match
        # another project named like `<project>-workspace-...`.
        if base not in recorded:
            die("no recorded operation for this project; pass --operation-id "
                "(the sync's error names it)")
        target, operation_id = base, recorded[base]
    else:
        # An explicit id names its operation: the path it was recorded under
        # (a preview or host target), else this project's deploy path.
        target = next((path for path, op in recorded.items() if op == operation_id), base)
    payload = {"ok": True, "name": name, "operation_id": operation_id, "target_path": target,
               "error": None}
    try:
        evidence = sr.inspect_remote_materialization(entry, target, operation_id)
        payload["state"] = evidence.get("state")
        payload["step"] = evidence.get("step")
        if operation == "reconcile":
            if evidence.get("state") not in ("idle", "complete"):
                payload.update(ok=False, error={"code": "remote_materialization_unsettled",
                    "message": f"receipt state is {evidence.get('state')}; nothing released"})
            else:
                payload["state"] = sr.reconcile_remote_materialization(entry, target, operation_id).get("state")
    except RemoteMaterializationUnknown:
        payload.update(ok=False, state="unknown", error={"code": "remote_materialization_unknown",
            "message": "no readable receipt for this operation (still running, another "
                       "operation's lock, or already released); nothing released"})
    if as_json:
        print(json.dumps(payload, sort_keys=True))
    elif payload["ok"]:
        ok(f"operation {operation_id} on {name}: {payload['state']}")
    else:
        print(f"error: {payload['error']['code']}: {payload['error']['message']}", file=sys.stderr)
    if not payload["ok"]:
        raise SystemExit(1)


def _cmd_pin(args, as_json: bool) -> None:
    """`sb remote pin <list|release> <name>` (spec 061 FR-012, FR-014)."""
    from sandbox.remote_runtime.pins import PinError, PinStore, local_holder
    operation = getattr(args, "name", None)
    name = getattr(args, "ssh_url", None)
    if operation not in {"list", "release"} or not name:
        die("usage: ./sb remote pin <list|release> <name> [--holder HOLDER] [--break-pin HOLDER] [--json]")
    entry = sr.get_remote(name)
    if not entry:
        die(f"no remote named '{name}'")
    own = local_holder()[0]
    try:
        store = PinStore(entry)
        if operation == "list":
            pins = [pin.as_mapping() for pin in store.list()]
            payload = {"ok": True, "name": name, "status": "observed",
                       "data": {"holder": own, "pins": pins}, "error": None}
        else:
            holder = getattr(args, "holder", None) or own
            if holder != own and holder not in _break_pin_args(args):
                payload = {"ok": False, "name": name, "status": "refused", "data": {},
                           "error": {"code": "remote_pin_not_owned",
                                     "message": f"pin {holder} belongs to another controller; "
                                                f"pass --break-pin {holder} to release it"}}
            else:
                released = store.release(holder)
                payload = {"ok": True, "name": name,
                           "status": "released" if released else "absent",
                           "data": {"holder": holder, "released": released}, "error": None}
    except PinError as exc:
        payload = {"ok": False, "name": name, "status": "degraded", "data": {},
                   "error": {"code": exc.code, "message": str(exc)}}
    if as_json:
        print(json.dumps(payload))
        if not payload["ok"]:
            raise SystemExit(1)
        return
    if not payload["ok"]:
        die(f"{payload['error']['code']}: {payload['error']['message']}")
    if operation == "list":
        pins = payload["data"]["pins"]
        if not pins:
            print(f"remote {name}: no runtime pins")
        for pin in pins:
            flag = "expired" if pin["expired"] else pin["state"]
            mine = " (this checkout)" if pin["holder"] == own else ""
            print(f"{pin['holder']}{mine} {flag} revision {pin['revision']} "
                  f"expires {pin['expires_at']} {pin['checkout_path']}")
    else:
        print(f"remote {name}: pin {payload['data']['holder']} {payload['status']}")


def _installed_protocol(entry: dict):
    from sandbox.remote_runtime.protocol import ControlProtocol
    installed = ((sr.remote_mcp_service_status(entry) or {}).get("control_protocol") or {}).get("installed")
    try:
        return ControlProtocol(installed["spoken"], installed["oldest_served"])
    except (KeyError, TypeError, ValueError):
        return None


def _record_network_ranges(name: str, listed: dict) -> None:
    """Echo assigned ranges into the local remote block for display only."""
    sr.put_remote(name, network_ranges=[
        {"range_id": r["range_id"], "cidr": r["cidr"], "subnet_prefix": r["subnet_prefix"]}
        for r in listed.get("ranges") or []])


def _network_range_hint(entry: dict) -> dict:
    """Best-effort FR-003 proposal for provision: never assigns, never fails."""
    from sandbox.remote_network import store as range_store
    from sandbox.remote_network.ranges import RangeError
    try:
        store = range_store.RangeStore(entry)
        assigned = store.list()["ranges"]
        if assigned:
            return {"state": "assigned", "ranges": len(assigned)}
        return {"state": "proposed", **store.propose()}
    except RangeError as exc:
        return {"state": "unknown", "reason": exc.code}




def _cmd_readiness(args, as_json: bool) -> None:
    """`sb remote readiness [NAME] [--project-dir DIR]` (spec 063 US2).

    ``not_ready`` rows are data; ``ok`` is false only when the check cannot
    run for the project at all."""
    from sandbox.readiness import check
    project_dir = getattr(args, "project_dir", None) or os.getcwd()
    data = check.run(project_dir, getattr(args, "name", None), include_disk_safeguards=True)
    first = (data.get("rows") or [{}])[0]
    if first.get("aspect") == "registration" and first.get("reason") == "invalid_project":
        payload = {"ok": False, "action": "readiness", "data": data,
                   "error": {"code": "invalid_project",
                             "message": f"no Sandbox project at {project_dir}"}}
    else:
        payload = {"ok": True, "action": "readiness", "data": data, "error": None}
    if as_json:
        print(json.dumps(payload, sort_keys=True))
    else:
        print(f"remote: {data.get('remote') or '(local)'}"
              f"  selection: {data.get('remote_selection') or '-'}")
        if safeguards := data.get("disk_safeguards"):
            stack = safeguards["hosted_stack_min_free_bytes"]
            scheduler = safeguards["job_scheduler_min_free_mb"]
            reservation = safeguards["remote_reservation_floor_gb"]
            stack_text = "unknown" if stack is None else f"{stack / 1024 ** 3:g} GiB free"
            scheduler_text = "unknown" if scheduler is None else f"{scheduler} MiB free"
            reservation_text = ("unknown" if reservation is None else
                                "disabled" if reservation == 0 else f"{reservation} GiB free after reservations")
            print(f"  Hosted stack admission minimum: {stack_text}")
            print(f"  Job scheduler minimum: {scheduler_text}")
            print(f"  Remote storage reservation floor: {reservation_text}")
        for item in data.get("rows") or []:
            detail = item.get("reason") or item.get("probe_state") or ""
            line = f"  {item['aspect']:<22} {item['state']:<15} {detail}"
            if item.get("remedy"):
                line += f"  -> {item['remedy']}"
            print(line.rstrip())
        proposed = data.get("proposed_range")
        if isinstance(proposed, dict):
            print(f"  proposed range: {proposed.get('cidr')}  -> {proposed.get('assign_command')}")
    if not payload["ok"]:
        raise SystemExit(1)


def _invalidate_readiness(name: str, *, before: bool = False) -> None:
    """Installs and range assignments change what a readiness proof attested.

    ``before`` runs ahead of the first remote write and fails closed: a proof
    that cannot be withdrawn must not survive the change it attests to. The
    call after the change fences checks that ran during it; if that one
    fails, the earlier rotation already withdrew every older proof, so it
    warns rather than reporting a completed change as failed."""
    from sandbox.readiness.check import invalidate, readiness_dir
    try:
        invalidate(name)
    except OSError as exc:
        from sandbox.core._paths import _sandbox_base
        location = readiness_dir(_sandbox_base(), name)
        if before:
            die(f"readiness_invalidation_failed: could not withdraw readiness proofs "
                f"for '{name}' in {location} ({exc.strerror or exc}); nothing was "
                "changed on the remote. Fix the directory permissions and retry.")
        print(f"warning: could not withdraw readiness proofs for '{name}' in {location} "
              f"({exc.strerror or exc}); delete that directory before the next submission.",
              file=sys.stderr)


def _cmd_network_range(args, as_json: bool) -> None:
    """`sb remote network-range <propose|assign|list> <name>` (spec 063 US1)."""
    from sandbox.remote_network import store as range_store
    from sandbox.remote_network.ranges import DEFAULT_SUBNET_PREFIX, RangeError
    operation = getattr(args, "name", None)
    name = getattr(args, "ssh_url", None)
    if operation not in {"propose", "assign", "list"} or not name:
        die("usage: ./sb remote network-range <propose|assign|list> <name> "
            "[--cidr CIDR] [--subnet-prefix N] [--confirm] [--json]")
    entry = sr.get_remote(name)
    if not entry:
        die(f"no remote named '{name}'")
    confirmed = _arg_true(args, "confirm")
    try:
        if operation == "propose":
            store = range_store.RangeStore(entry)
            payload = {"ok": True, "name": name, "status": "proposed",
                       "data": store.propose(), "error": None}
        elif operation == "assign":
            cidr = getattr(args, "cidr", None)
            if not cidr:
                raise RangeError("range_invalid", "assign needs --cidr")
            prefix = getattr(args, "subnet_prefix", None)
            prefix = DEFAULT_SUBNET_PREFIX if prefix is None else prefix
            store = range_store.RangeStore(
                entry, installed_protocol=_installed_protocol(entry) if confirmed else None)
            if confirmed:
                _invalidate_readiness(name, before=True)
            result = store.assign(cidr, prefix, confirm=confirmed)
            payload = {"ok": True, "name": name, "status": result["status"],
                       "data": result, "error": None}
            if confirmed:
                # Invalidate first: the assignment applied even if the
                # follow-up inventory read fails.
                _invalidate_readiness(name)
                _record_network_ranges(name, store.list())
        else:
            store = range_store.RangeStore(entry)
            listed = store.list()
            _record_network_ranges(name, listed)
            payload = {"ok": True, "name": name, "status": "observed", "data": listed, "error": None}
    except RangeError as exc:
        payload = {"ok": False, "name": name,
                   "status": "unknown" if exc.code == "range_inventory_unknown" else "refused",
                   "data": {}, "error": {"code": exc.code, "message": str(exc), "data": exc.data}}
    if as_json:
        print(json.dumps(payload))
        if not payload["ok"]:
            raise SystemExit(1)
        return
    if not payload["ok"]:
        error = payload["error"]
        remedy = error["data"].get("remedy")
        die(f"{error['code']}: {error['message']}" + (f"; run `{remedy}`" if remedy else ""))
    data = payload["data"]
    if operation == "propose":
        print(f"remote {name}: proposed {data['proposed']} (/{data['subnet_prefix']} subnets, "
              f"capacity {data['capacity']})")
        print(f"  assign with: {data['assign_command']}")
    elif operation == "assign":
        print(f"remote {name}: range {data['range_id']} {payload['status']} (capacity {data['capacity']})")
        if payload["status"] == "planned":
            print(f"  re-run with --confirm: {data['confirm_command']}")
    else:
        if not data["ranges"]:
            print(f"remote {name}: no development ranges")
        for row in data["ranges"]:
            print(f"{row['range_id']} {row['cidr']} /{row['subnet_prefix']} capacity {row['capacity']}")
        print(f"allocations: {len(data['allocations'])}" + (" (truncated)" if data["truncated"] else ""))


def _cmd_service(args, as_json: bool) -> None:
    """`sb remote service <status|diagnostics|migrate|stop> <name>` service contract."""
    operation = getattr(args, "name", None)
    name = getattr(args, "ssh_url", None)
    # Keep the common read-only probe ergonomic: when ``service`` receives a
    # single positional remote name, treat it as ``service status <name>``.
    # Mutating and diagnostic operations still require their explicit verb so
    # an incomplete command cannot silently change remote state.
    if name is None and operation not in {
            None, "status", "diagnostics", "refresh", "migrate", "rollback", "releases",
            "cleanup-broker", "stop", "capability"}:
        name = operation
        operation = "status"
    if operation not in {"status", "diagnostics", "refresh", "migrate", "rollback", "releases",
                         "cleanup-broker", "stop", "capability"} or not name:
        die("usage: ./sb remote service <status|diagnostics|refresh|migrate|rollback|releases|cleanup-broker|stop|capability> <name> [--plan|--confirm]")
    if operation == "diagnostics" and _arg_true(args, "ssh"):
        die("--ssh diagnostics are no longer supported; use the authenticated remote service")
    if _arg_true(args, "processes") and operation != "diagnostics":
        die("--processes requires `remote service diagnostics <name>`")
    if _arg_true(args, 'adopt_compatible_revision') and operation != 'refresh':
        die('--adopt-compatible-revision requires remote service refresh')
    if _arg_true(args, 'tailnet_only') and operation != 'refresh':
        die('--tailnet-only requires remote service refresh')
    confirmed = _arg_true(args, "confirm")
    entry = {}
    try:
        entry = (sr.get_remote(name, adopt_joined=False) if operation == 'refresh' else sr.get_remote(name))
        if not entry:
            die(f"no remote named '{name}'")
        if operation == "refresh":
            tailnet_only = _arg_true(args, 'tailnet_only')
            if not tailnet_only and (entry.get("joined") is not True or entry.get("control_access") != "tailnet"):
                raise ValueError("refresh requires an existing joined tailnet registration")
            from sandbox.remote_runtime.join_identity import discover_join_identity
            requested_profile = _arg_str(args, 'front_door')
            if tailnet_only:
                if requested_profile is not None:
                    raise ValueError('Tailnet transport adoption preserves the observed existing front door')
                from sandbox.remote_runtime.join_owner_transport import adopt_owner_tailnet
                evidence = adopt_owner_tailnet(name, entry,
                    request=sr.remote_host_memory_request,
                    observe=lambda selected, **options: sr._remote_mcp_service_status_via_ssh(
                        selected, metadata_only=True, **options),
                    connect=lambda selected: _first_ssh_login(selected['ssh'], None),
                    profile=_joined_profile_evidence,
                    adopt_revision=_arg_true(args, 'adopt_compatible_revision'))
            elif _arg_true(args, 'adopt_compatible_revision'):
                if requested_profile is not None:
                    raise ValueError('revision cache adoption does not replace a front-door profile')
                from sandbox.remote_runtime.join_revision import adopt_compatible_join_revision
                evidence = adopt_compatible_join_revision(name, entry, sr.remote_host_memory_request,
                                                          sr._remote_mcp_service_status_via_ssh)
            else:
                evidence = discover_join_identity(name, entry, sr.remote_host_memory_request)
                cleared = ()
                if requested_profile is not None:
                    evidence.update(_joined_profile_evidence(entry, evidence, requested_profile))
                    from sandbox.remote_runtime.join_profile import REQUESTED_PROFILE
                    cleared = (REQUESTED_PROFILE,)
                sr.put_remote(name, _expected=entry, **({'_remove': cleared} if cleared else {}), **evidence)
            payload = {"ok": True, "name": name, "status": "refreshed",
                       "data": evidence, "error": None}
        elif operation == "capability":
            from sandbox.owned_storage_lifecycle.service import build_authority_lifecycle_service
            lifecycle_service = build_authority_lifecycle_service()
            cap = lifecycle_service.evaluate_capability(remote_identity=name)
            available = cap.get("ok") is True
            payload = {"ok": available, "name": name,
                       "status": "observed" if available else "degraded",
                       "data": cap,
                       "error": None if available else {
                           "code": cap.get("code"), "message": cap.get("message")}}
        elif operation == "status":
            service = sr.remote_mcp_service_status(entry)
            available = service.get("probe_state", "complete") == "complete"
            if available:
                service.update(_pin_listing(entry))
            ssh_state = (service.get("ssh_access") or {}).get("state")
            control_only = (not available and tailnet_ssh.joined(entry)
                            and (service.get("control_admission") or {}).get("state") == "admitted"
                            and ssh_state in {"denied", "check_required"})
            payload = {
                "ok": available or control_only, "name": name,
                "status": "observed" if available else ("control_only" if control_only else "degraded"),
                "data": service,
                "error": None if available or control_only else {
                    "code": service.get("probe_error") or "remote_service_probe_unavailable",
                    "message": "bounded remote service evidence is incomplete; retry after SSH/systemd responds",
                },
            }
            if control_only:
                # Control access is the read this command promises; the unit
                # details it cannot read need the SSH the policy refuses.
                service["ssh_access"]["check"] = tailnet_ssh.check_command(entry)
                payload["next_step"] = (
                    "Control access is admitted. "
                    + (tailnet_ssh.denied_message(entry) if ssh_state == "denied"
                       else tailnet_ssh.check_required_hint(entry))
                    + " Service unit details need SSH too.")
        elif operation == "diagnostics":
            diagnostics = sr.remote_diagnostics(
                entry, include_processes=_arg_true(args, "processes")
            )
            payload = {"ok": True, "name": name, "status": "observed",
                       "data": diagnostics, "error": None}
        elif operation == "migrate":
            transport = entry.get("control_transport") or "https"
            bind = (entry.get("tailscale_host") if transport == "tailscale" else "127.0.0.1")
            if not isinstance(bind, str) or not bind:
                raise ValueError("remote service bind is unavailable; provision its control transport first")
            preserve_credentials = (entry.get('joined') is True
                and entry.get('control_transport') == 'tailscale' and entry.get('control_access') == 'tailnet')
            token = None if preserve_credentials else entry.get("bearer_token")
            if not token and not preserve_credentials:
                raise ValueError('owner_service_context_unavailable: existing owner credential context is unavailable')
            # Tailscale is a direct private bind, not a public reverse-proxy
            # origin. Passing its control URL as ``public_url`` changes the
            # service ownership marker and makes a valid existing unit look
            # foreign during a routine migration.
            public_url = entry.get("control_url") if transport == "https" else None
            observed = sr.remote_mcp_service_status(entry)
            owner_observation = None
            if preserve_credentials:
                from sandbox.remote_runtime.owner_service import probe_joined_owner_service
                owner_observation = probe_joined_owner_service(entry, bind,
                    int(entry.get('mcp_port') or sr.DEFAULT_MCP_PORT), sr.ssh_run)
            if confirmed and observed.get("probe_state", "complete") != "complete":
                raise RuntimeError(
                    observed.get("probe_error") or "remote_service_probe_unavailable")
            source_revision = None
            target_revision = observed.get("local_runtime_revision")
            acknowledged_pins: list[str] = []
            ignored_jobs: list[str] = []
            if confirmed:
                # Re-read pins at the moment of acting; refuse before any write.
                _would_break, acknowledged_pins = _migrate_pin_gate(
                    entry, args, target_revision)
                # Early, read-only: refuse before the upload. The install gate
                # repeats this under the job admission lock, which decides.
                ignored_jobs = _ignore_job_args(args)
                _migrate_jobs_precheck(entry, ignored_jobs)
                source_revision = _local_git_revision()
                upload_timeout = _runtime_source_upload_timeout_arg(args)
                _invalidate_readiness(name, before=True)
                staged_source = _upload_runtime_source(
                    entry, source_revision=source_revision,
                    upload_timeout=upload_timeout
                )
                _assert_clean_source_revision(source_revision)
            plan = sr.migrate_remote_mcp_service(
                entry, bind, int(entry.get("mcp_port") or sr.DEFAULT_MCP_PORT), token,
                public_url, confirm=confirmed,
                legacy_pidfile=observed.get("legacy_pidfile") == "present",
                source_revision=source_revision,
                staged_source=staged_source if confirmed else None,
                acknowledged_pins=acknowledged_pins,
                **({'preserve_credentials': True} if preserve_credentials else {}),
                **({'ignored_jobs': ignored_jobs} if ignored_jobs else {}),
            )
            plan["observed"] = observed
            if owner_observation is not None:
                plan['preflight_owner_observation'] = owner_observation
            plan["legacy_pidfile_detected"] = observed.get("legacy_pidfile") == "present"
            if not confirmed:
                listing = _pin_listing(entry)
                plan["pins_state"] = listing["pins_state"]
                plan["would_break_pins"] = [
                    pin for pin in listing["pins"] or ()
                    if not pin["expired"] and pin["state"] == "active"
                    and pin["revision"] != target_revision]
                from sandbox.remote_runtime.protocol import local_protocol
                oldest = local_protocol().oldest_served
                plan["stops_serving_below_protocol"] = oldest
                plan["protocol_note"] = (
                    f"after this migrate the remote serves compatible-mode controllers "
                    f"speaking control protocol {oldest} through {local_protocol().spoken}; "
                    f"controllers below {oldest} are refused")
                from sandbox.hosting import login_reapply_plan
                plan["login_reapply"] = login_reapply_plan.plan(entry, sr.ssh_run)
                plan["active_jobs"] = _active_jobs_listing(entry)
                # Only jobs a restart would kill block: every one on a host
                # still in the old layout, else supervisors left in the
                # service's cgroup (sandbox.remote_runtime.releases).
                blocking = _active_jobs_listing(entry, blocking=True)
                if blocking["count"] is None:
                    plan["blockers"] = [{"code": "remote_jobs_gate_unavailable"}]
                else:
                    plan["blockers"] = [] if not blocking["count"] else [{
                        "code": "remote_jobs_active", "count": blocking["count"],
                        "jobs": blocking["jobs"]}]
            if observed.get("runtime_revision_state") == "mismatch":
                # One remote serves one runtime revision. Replacing it breaks
                # any other checkout or deploy that requires the installed one.
                plan["replaces_revision"] = observed.get("installed_runtime_revision")
                plan["warnings"] = [
                    "this replaces installed runtime revision "
                    f"{observed.get('installed_runtime_revision')} with "
                    f"{observed.get('local_runtime_revision')}; other checkouts or "
                    "deploys pinned to the installed revision will fail their "
                    "runtime check until they migrate again"]
            if confirmed:
                sr.put_remote(name, mcp_service=plan["service"])
                _invalidate_readiness(name)
                if acknowledged_pins:
                    # Only after a completed install: a failed or indeterminate
                    # migrate raised above and breaks no pin.
                    from sandbox.remote_runtime.pins import PinError, PinStore, local_holder
                    try:
                        plan["broken_pins"] = PinStore(entry).break_pins(
                            acknowledged_pins, local_holder()[0])
                    except PinError:
                        plan["broken_pins"] = []
                        plan.setdefault("warnings", []).append(
                            "acknowledged pins could not be marked broken; their holders "
                            "will see an exact-revision refusal instead")
                # Report the post-apply state; the pre-apply observation still
                # showed the old revision and read as a failed migration.
                plan["observed"] = sr.remote_mcp_service_status(
                    {**entry, "mcp_service": plan["service"]})
                kept = plan["observed"].get("installed_source_revision")
                if isinstance(kept, str) and kept != source_revision:
                    plan.setdefault("warnings", []).append(
                        f"the release built from {kept} was kept: {source_revision} changes "
                        "only files the runtime never reads (docs, tests)")
            payload = {"ok": True, "name": name, "status": plan["status"], "data": plan, "error": None}
        elif operation == "releases":
            payload = {"ok": True, "name": name, "status": "observed",
                       "data": sr.remote_runtime_releases(entry), "error": None}
        elif operation == "rollback":
            # Flip current back to previous (sandbox.remote_runtime.releases).
            if confirmed:
                ignored_jobs = _ignore_job_args(args)
                planned = sr.rollback_remote_mcp_service(entry)
                if planned.get("blockers"):
                    raise RuntimeError("remote_runtime_rollback_unavailable: no complete previous release")
                _would_break, acknowledged_pins = _migrate_pin_gate(
                    entry, args, planned["target_runtime_revision"])
                _invalidate_readiness(name, before=True)
                plan = sr.rollback_remote_mcp_service(
                    entry, confirm=True, acknowledged_pins=acknowledged_pins,
                    ignored_jobs=ignored_jobs)
                sr.put_remote(name, mcp_service=plan["service"])
                _invalidate_readiness(name)
                plan["observed"] = sr.remote_mcp_service_status(
                    {**entry, "mcp_service": plan["service"]})
            else:
                plan = sr.rollback_remote_mcp_service(entry)
            payload = {"ok": True, "name": name, "status": plan["status"], "data": plan, "error": None}
        elif operation == "cleanup-broker":
            observed = sr.remote_mcp_service_status(entry)
            plan = {
                "status": "planned", "requires_confirm": True,
                "runtime_revision_state": observed.get("runtime_revision_state"),
                "steps": [
                    "require the installed Sandbox runtime revision to match this CLI",
                    "install the fixed root-owned CI cleanup helper and owner-scoped sudo rule",
                    "pin the exact deploy, workspace-metadata, and CI artifact roots",
                    "verify the helper capability without deleting data",
                ],
            }
            if confirmed:
                if observed.get("probe_state", "complete") != "complete":
                    raise RuntimeError(
                        observed.get("probe_error") or "remote_service_probe_unavailable")
                if observed.get("runtime_revision_state") != "match":
                    # The exact match stays: this installs root-owned code, so
                    # it must be the code this operator checked out. Migrating
                    # replaces the runtime every controller on the remote uses,
                    # so it is the second choice (audit, incident 244fbbaa).
                    # No "./sb": the error path redacts path-like text.
                    source = observed.get("installed_source_revision")
                    source = source if isinstance(source, str) \
                        and re.fullmatch(r"[0-9a-f]{40}", source) else None
                    # A name that equals its SSH host would be redacted.
                    shown = (name if sr.redact_ssh_connection(name, entry) == name
                             else "<remote>")
                    where = (f"a Sandbox checkout at commit {source}" if source else
                             "a Sandbox checkout at the installed revision "
                             f"(`sb remote service status {shown} --json`)")
                    raise ValueError(
                        "remote runtime revision does not match this checkout; the "
                        "cleanup broker installs root-owned code, so run this command "
                        f"from {where}. Migrating the remote "
                        f"(`sb remote service migrate {shown} --confirm --json`) also "
                        "works, but replaces the runtime for every controller using it")
                command = (
                    # sb-src is the compatibility link to the current
                    # release (sandbox.remote_runtime.releases).
                    "set -eu; runtime=$(readlink -f \"$HOME/sandbox/sb-src\"); "
                    "test -d \"$runtime\" && test ! -L \"$runtime\"; "
                    "python3 \"$runtime/scripts/provision_ci_cleanup_broker.py\" "
                    "--confirm --json"
                )
                try:
                    result = sr.ssh_run(entry, command, timeout=180)
                except (subprocess.SubprocessError, OSError) as exc:
                    raise RuntimeError("CI cleanup broker installation was interrupted") from exc
                try:
                    installed = json.loads((result.stdout or "").strip())
                except (TypeError, ValueError):
                    installed = {}
                if result.returncode != 0 or installed.get("ok") is not True:
                    diagnostic = sr._safe_remote_diagnostic(result, entry, limit=500)
                    raise RuntimeError(
                        "CI cleanup broker installation failed"
                        + (f": {diagnostic}" if diagnostic else ""))
                plan.update(installed)
                plan["status"] = "installed"
            payload = {"ok": True, "name": name,
                       "status": plan["status"], "data": plan, "error": None}
        else:
            if not confirmed:
                payload = {"ok": True, "name": name, "status": "planned",
                           "data": {"requires_confirm": True, "action": "stop"}, "error": None}
            else:
                sr.stop_remote_mcp_server(entry)
                payload = {"ok": True, "name": name, "status": "stopped", "data": {}, "error": None}
    except (RuntimeError, ValueError, subprocess.SubprocessError, OSError) as exc:
        if (isinstance(getattr(exc, "code", None), str)
                and re.fullmatch(r'[a-z][a-z0-9_]{1,80}', exc.code)):
            code = exc.code
        elif isinstance(exc, (RemoteRuntimeSourceTimeout, RemoteRuntimeSourceIndeterminate)):
            code = exc.code
        elif str(exc).startswith("remote_runtime_pins_unacknowledged:"):
            code = "remote_runtime_pins_unacknowledged"
        else:
            code = (str(exc) if str(exc) in {
                "remote_service_ownership_unknown", "remote_service_rollback_indeterminate",
                "remote_service_probe_timeout", "remote_service_probe_transport_failed",
                "remote_service_probe_output_missing", "remote_service_probe_output_invalid",
                "remote_service_probe_unavailable", "remote_runtime_pins_unavailable",
                "systemd_unavailable", "timeout_command_unavailable",
                "systemctl_probe_timeout", "systemctl_probe_unavailable",
                "systemctl_probe_incomplete", "loginctl_probe_timeout",
                "loginctl_probe_unavailable"}
                else "remote_service_failed")
        payload = {"ok": False, "name": name, "status": "degraded", "data": {},
                   "error": {"code": code, "message": sr.redact_ssh_connection(str(exc), entry)}}
        if isinstance(getattr(exc, "jobs", None), list):
            payload["error"]["jobs"] = exc.jobs
            payload["error"]["job_count"] = exc.job_count
    if as_json:
        print(json.dumps(payload))
        if operation in ("status", "capability", "refresh", "migrate",
                         "cleanup-broker") and not payload["ok"]:
            raise SystemExit(1)
    elif payload["ok"]:
        print(f"remote service {name}: {payload['status']}")
        if payload.get("next_step"):
            print(payload["next_step"])
        verdict = (payload.get("data") or {}).get("compatibility") if operation == "status" else None
        if isinstance(verdict, dict) and verdict.get("ok") is False:
            from sandbox.resources.runtime_mismatch import mismatch_message
            print(mismatch_message(payload["data"], name, state=verdict.get("state")))
        slots = (payload.get("data") or {}).get("job_slots") if operation == "diagnostics" else None
        if isinstance(slots, dict):
            from sandbox.jobs.scheduler import capacity_line
            print(capacity_line(slots))
    else:
        die(f"{payload['error']['code']}: {payload['error']['message']}")


def _require_name(args) -> str:
    name = getattr(args, "name", None)
    if not name:
        die("a remote name is required for this action, e.g. "
            "`./sb remote add myvps <ssh-connection>`")
    return name


def _cmd_add(args, as_json: bool) -> None:
    name = _require_name(args)
    ssh_url = getattr(args, "ssh_url", None)
    if not ssh_url:
        die("`./sb remote add <name> <ssh_url>` requires an ssh_url, "
            "e.g. `./sb remote add myvps <ssh-connection>`")
    try:
        name = sr.validate_remote_name(name)
    except ValueError as e:
        die(str(e))
    try:
        ssh_target = sr.remote_ssh_parts(ssh_url)["target"]
        port = sr.remote_ssh_parts(ssh_url)["port"]
    except ValueError as e:
        die(str(e))
    if port:
        ssh_target = f"{ssh_target}:{port}"
    requested = _arg_str(args, "front_door")
    existing = sr.get_remote(name, adopt_joined=False)
    front_door = _checked_front_door(name, existing, requested, ssh_target=ssh_target)
    fields = {"ssh": ssh_target, "provisioned": False}
    if front_door is not None:
        fields["front_door"] = front_door
    # Same fields as `remote set-origin`: hosted DNS needs a public origin.
    ipv4, ipv6 = _arg_str(args, "ipv4"), _arg_str(args, "ipv6")
    if ipv4:
        fields["origin_ipv4"] = ipv4
    if ipv6:
        fields["origin_ipv6"] = ipv6
    floor = getattr(args, "storage_floor_gb", None)
    if floor is not None:
        from sandbox.resources.storage_floor import MAX_FLOOR_GB
        if type(floor) is not int or not 0 <= floor <= MAX_FLOOR_GB:
            die(f"--storage-floor-gb must be between 0 and {MAX_FLOOR_GB}")
        fields["storage_floor_gb"] = floor
    entry = sr.put_remote(name, **fields)
    result = {"ok": True, "name": name, "ssh_configured": bool(entry.get("ssh")), "error": None}
    if ipv4 or ipv6:
        result["origin_ipv4_configured"] = bool(entry.get("origin_ipv4"))
        result["origin_ipv6_configured"] = bool(entry.get("origin_ipv6"))
    if entry.get("front_door"):
        result["front_door"] = entry["front_door"]
    if as_json:
        print(json.dumps(result))
    else:
        ok(f"registered remote '{name}'")
        print("  next: ./sb remote provision " + name)


def _checked_front_door(name: str, entry: dict | None, requested: str | None, *,
                        ssh_target: str | None = None) -> str | None:
    """Validate a requested front-door mode; refuse switching a remote that hosts.

    Returns the mode to record, or None when nothing should be written (no
    request, or the request equals the recorded mode). Caddy stays implicit.
    """
    from sandbox.hosting.front_door import (
        DEFAULT_FRONT_DOOR, FrontDoorError, front_door_mode, validate_mode)
    if requested is None:
        return None
    try:
        mode = validate_mode(requested)
        current = front_door_mode(entry) if entry else None
    except FrontDoorError as exc:
        die(str(exc))
    if current == mode:
        return None
    if entry is None and mode == DEFAULT_FRONT_DOOR:
        return None
    if entry is not None:
        hosted = sorted(key for key in (hosting_state_keys() or [])
                        if key.startswith(name + "/"))
        if hosted:
            die("front_door_switch_refused: remote '" + name + "' already hosts "
                + ", ".join(hosted[:5]) + "; choose the front door on a remote that hosts nothing")
        if entry.get("provisioned") and entry.get("control_transport") == "https":
            die("front_door_switch_refused: remote '" + name + "' already serves its HTTPS "
                "control route through " + str(current) + "; choose the front door before provisioning")
    target = (entry or {}).get("ssh") or ssh_target
    if target:
        from sandbox.hosting.front_door import nginx as nginx_edge
        try:
            facts = nginx_edge.probe({**(entry or {}), "ssh": target})
        except (FrontDoorError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
            if entry is None:
                # A first registration may be offline; provision re-checks
                # before it changes anything.
                return mode
            die("front_door_probe_failed: could not inspect the remote before recording its "
                f"front door: {sr.redact_ssh_connection(str(exc), entry)}")
        caddy = facts.get("sandbox_caddy") or {}
        caddy_listening = any("caddy" in (row.get("processes") or [])
                              for row in facts.get("listeners") or [])
        if mode == "nginx" and (caddy.get("active") or caddy_listening or facts.get("caddy_routes")):
            die("front_door_caddy_present: Sandbox's Caddy is installed or listening on '"
                + name + "'; remove Sandbox's Caddy routes and service first (Sandbox never "
                "removes it implicitly)")
        if mode == "caddy" and facts.get("nginx_routes"):
            die("front_door_switch_refused: '" + name + "' still has Sandbox nginx routes; "
                "remove them with `./sb remote edge " + name + " --remove-route <route> --confirm`")
    return mode


def hosting_state_keys() -> list[str]:
    import sandbox.core._hosting as hosting
    return list((hosting.load_host_state().get("hosts") or {}).keys())


def _provider_label(entry: dict) -> str:
    """Return only provider metadata safe for public CLI output."""
    provider = entry.get("provider")
    if not isinstance(provider, str):
        return "unknown"
    try:
        return sr.validate_remote_name(provider)
    except ValueError:
        return "unknown"


def _project_selected_remote(project_dir) -> tuple[str | None, str]:
    """Return (remote name, source) the project's runtime block selects."""
    from sandbox.application.context import load_project_descriptor
    from sandbox.config.runtime import normalize_runtime_policy
    try:
        descriptor = load_project_descriptor(project_dir)
    except SystemExit:
        die(f"could not resolve project at {project_dir}")
    except Exception as exc:  # noqa: BLE001 - surfaced as a bounded CLI error
        die(f"could not resolve project at {project_dir}: {exc}")
    try:
        runtime = normalize_runtime_policy((descriptor or {}).get("runtime"))
    except ValueError as exc:
        die(f"project runtime configuration is invalid: {exc}")
    remote = runtime.get("remote")
    if not remote:
        return None, "none"
    return remote, ("project-default" if runtime.get("default") == "remote" else "project")


def _cmd_list(args, as_json: bool) -> None:
    project_dir = getattr(args, "project_dir", None)
    if not isinstance(project_dir, (str, Path)):
        project_dir = None
    selected_name = selection_source = None
    if project_dir:
        selected_name, selection_source = _project_selected_remote(project_dir)
    remotes = sr.list_remotes()
    rows = []
    for name, entry in sorted(remotes.items()):
        reachability = sr.check_reachable_diagnostic(entry)
        rows.append({
            "name": name,
            "ssh_configured": bool(entry.get("ssh")),
            "reachable": bool(reachability.get("reachable")),
            "reachability": {
                "state": reachability.get("state", "probe_unavailable"),
                "latency_ms": reachability.get("latency_ms"),
            },
            "provisioned": bool(entry.get("provisioned")),
            "provider": _provider_label(entry),
            "storage_floor_gb": entry.get("storage_floor_gb", 0),
        })
        if project_dir:
            rows[-1]["selected"] = name == selected_name
    if as_json:
        payload = {"ok": True, "remotes": rows, "error": None}
        if project_dir:
            payload["selection"] = {
                "remote": selected_name,
                "source": selection_source,
                "registered": selected_name in remotes if selected_name else False,
            }
        print(json.dumps(payload))
        return
    if not rows:
        info("no remotes registered — add one with `./sb remote add <name> <ssh_url>`")
        return
    for r in rows:
        reach = "reachable" if r["reachable"] else "unreachable"
        prov = "provisioned" if r["provisioned"] else "not provisioned"
        state = r["reachability"]["state"]
        marker = "* " if r.get("selected") else "  "
        suffix = " [selected by project]" if r.get("selected") else ""
        print(f"{marker}{r['name']}  {reach} ({state}), {prov}, provider {r['provider']}, storage floor {r['storage_floor_gb']} GB{suffix}")
    if project_dir:
        if selected_name and selected_name not in remotes:
            info(f"project selects remote '{selected_name}', which is not registered")
        elif not selected_name:
            info("this project does not select a remote (no runtime.remote)")


def _cmd_set_origin(args, as_json: bool) -> None:
    name = _require_name(args)
    entry = sr.get_remote(name)
    if not entry:
        die(f"no remote named '{name}'")
    ipv4 = getattr(args, "ipv4", None)
    ipv6 = getattr(args, "ipv6", None)
    if not ipv4 and not ipv6:
        die("remote set-origin requires --ipv4 and/or --ipv6")
    entry = sr.put_remote(name, origin_ipv4=ipv4, origin_ipv6=ipv6)
    result = {"ok": True, "name": name, "origin_ipv4_configured": bool(entry.get("origin_ipv4")),
              "origin_ipv6_configured": bool(entry.get("origin_ipv6")), "error": None}
    if as_json:
        print(json.dumps(result))
    else:
        ok(f"stored public origin address for '{name}'")


def _cmd_set_panel(args, as_json: bool) -> None:
    """Record the origin of the server's web panel; stack rows build panel_url from it."""
    from sandbox.commands.host_stack import _panel_base
    name = _require_name(args)
    if not sr.get_remote(name):
        die(f"no remote named '{name}'")
    url = _panel_base({"panel_url": getattr(args, "ssh_url", None)})
    if url is None:
        die("remote set-panel requires the panel's address without a path or login, "
            "such as http://my-server.my-tailnet.ts.net:8780")
    sr.put_remote(name, panel_url=url)
    if as_json:
        print(json.dumps({"ok": True, "name": name, "panel_url": url, "error": None}))
    else:
        ok(f"stored the web panel address for '{name}'")


def _cmd_set_storage_floor(args, as_json: bool) -> None:
    """Spec 066: record the free space remote test/job work must leave."""
    from sandbox.resources.storage_floor import MAX_FLOOR_GB
    name = _require_name(args)
    if not sr.get_remote(name):
        die(f"no remote named '{name}'")
    value = getattr(args, "storage_floor_gb", None)
    if isinstance(value, bool) or not isinstance(value, int) \
            or value < 0 or value > MAX_FLOOR_GB:
        die(f"remote set-storage-floor requires --gb between 0 and {MAX_FLOOR_GB}")
    _invalidate_readiness(name, before=True)
    entry = sr.put_remote(name, storage_floor_gb=value)
    _invalidate_readiness(name)
    result = {"ok": True, "name": name,
              "storage_floor_gb": entry.get("storage_floor_gb") or 0, "error": None}
    if as_json:
        print(json.dumps(result))
    elif value:
        ok(f"remote '{name}' keeps {value} GB free: remote test/job submissions "
           "that would cross it are refused")
    else:
        ok(f"cleared the storage floor for '{name}'")


def _cmd_rebind_host(args, as_json: bool) -> None:
    """Keep recorded delivery evidence valid after a remote's connection changed.

    Refuses unless every hosted target recorded on this remote names one host
    identity and one machine, and the service now reached proves that machine.
    """
    from sandbox.commands.hosting import _authenticated_machine_identity
    from sandbox.core import _hosting
    from sandbox.delivery.context import registered_host_digest, registration_digest
    name = _require_name(args)
    entry = sr.get_remote(name)
    if not entry:
        die(f"no remote named '{name}'")
    evidence = [
        (record.get("hosting_operation") or {}).get("evidence") or {}
        for key, record in _hosting.load_host_state()["hosts"].items()
        if key.startswith(f"{name}/")]
    recorded = {item.get("host_identity") for item in evidence}
    machines = {item.get("machine_identity") for item in evidence}
    if not evidence:
        die(f"rebind_evidence_missing: no hosted target is recorded on '{name}'")
    if len(recorded) != 1 or len(machines) != 1 or not all(recorded | machines):
        die(f"rebind_evidence_ambiguous: hosted targets on '{name}' do not agree on one host")
    registered, machine = recorded.pop(), machines.pop()
    try:
        observed = _authenticated_machine_identity(name)
    except Exception as exc:  # Any failure to prove the machine refuses the rebind.
        die(f"rebind_machine_unproven: {type(exc).__name__}")
    if observed != machine:
        die(f"rebind_machine_mismatch: '{name}' is not the machine its targets were deployed to")
    home = sr.resolve_sandbox_home(entry)
    accepted = registration_digest(entry, name, home)
    status = "already_bound" if registered_host_digest(entry, name, home) == registered else (
        "rebound" if getattr(args, "confirm", False) else "planned")
    if status == "rebound":
        _invalidate_readiness(name, before=True)
        sr.put_remote(name, _expected=entry, host_identity_pin={
            "registered_digest": registered, "accepted_digest": accepted,
            "machine_identity": machine,
            "confirmed_at": datetime.now(timezone.utc).isoformat()})
        _invalidate_readiness(name)
    result = {"ok": True, "name": name, "status": status, "registered_digest": registered,
              "accepted_digest": accepted, "targets": len(evidence), "error": None}
    if as_json:
        print(json.dumps(result))
    elif status == "planned":
        ok(f"'{name}' can be rebound for {len(evidence)} target(s); add --confirm to record it")
    else:
        ok(f"'{name}' is bound to its recorded host identity ({status})")


_TAILNET_NETWORKS = (ipaddress.ip_network("100.64.0.0/10"), ipaddress.ip_network("fd7a:115c:a1e0::/48"))
_TAILSCALE_SSH_REFUSALS = REFUSALS


def _tailscale_ssh_run(entry: dict, command: str, *, timeout: int, changes: bool = False):
    """One bounded Tailscale command on the server; a timeout is a typed refusal."""
    try:
        return sr.ssh_run(entry, command, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        check = tailnet_ssh.symptom(exc) == tailnet_ssh.CHECK_REQUIRED
    state = ("whether the setting changed is unknown: run `sb remote tailscale-ssh status NAME` first"
             if changes else "this command changed nothing")
    if check:
        # The prompt holds a sign-in URL. Never repeat it.
        raise Refusal("tailscale_ssh_check_required",
                      "Tailscale SSH waits for a browser check (re-authentication) before it lets this "
                      f"machine in; {state}. Run `tailscale ssh` to the server in a terminal and finish "
                      "the check, then retry")
    raise Refusal("remote_ssh_timeout",
                  f"the server did not answer within {timeout} seconds; {state}. Check the connection "
                  "with `sb remote readiness NAME`", retryable=not changes)


def _tailscale_ssh_enabled(entry: dict, *, changed: bool = False) -> bool:
    result = _tailscale_ssh_run(entry, "tailscale debug prefs", timeout=15, changes=changed)
    if result.returncode != 0:
        die("tailscale_unavailable: could not read Tailscale settings on the remote")
    try:
        return json.loads(result.stdout)["RunSSH"] is True
    except (ValueError, KeyError, TypeError):
        die("tailscale_unavailable: could not read Tailscale settings on the remote")


def _is_tailnet_ip(value: str) -> bool:
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return False
    return any(address in network for network in _TAILNET_NETWORKS)


def _target_is_on_tailnet(entry: dict) -> bool:
    host = sr.remote_ssh_parts(entry)["target"].rpartition("@")[2].strip("[]").rstrip(".").lower()
    return host.endswith(".ts.net") or _is_tailnet_ip(host)


def _tailscale_ssh_login(entry: dict, user: str) -> str:
    """Try Sandbox's own kind of login: `ok`, `denied` by policy, or `unknown`."""
    try:
        result = sr.ssh_run(entry, "tailscale ip -4", timeout=15)
    except subprocess.TimeoutExpired:
        return "unknown"
    address = result.stdout.strip()
    if result.returncode != 0 or not _is_tailnet_ip(address):
        return "unknown"
    # A throwaway file: Tailscale SSH answers with its own host key on this address.
    with tempfile.TemporaryDirectory() as directory:
        try:
            selected = {'ssh': f'{user}@{address}', 'joined': True, 'control_transport': 'tailscale',
                        'tailscale_host': address}
            argv = sr.ssh_command_args(selected, 'true', multiplex=False)
            argv[-2:-2] = ['-o', 'StrictHostKeyChecking=accept-new',
                          '-o', f'UserKnownHostsFile={directory}/known_hosts']
            login = subprocess.run(
                argv,
                capture_output=True, text=True, timeout=30, check=False)
        except subprocess.TimeoutExpired:
            return "unknown"  # No policy-denial response was observed.
        except OSError:
            return "unknown"
    if login.returncode == 0:
        return "ok"
    refusal = login.stderr.lower()
    return "denied" if any(text in refusal for text in _TAILSCALE_SSH_REFUSALS) else "unknown"


def _cmd_tailscale_ssh(args, as_json: bool) -> None:
    """`sb remote tailscale-ssh <status|enable|disable> <name> [--confirm]`.

    Optional and off by default. It never changes the registered SSH target or
    the control connection, so deployments keep using what they use today.
    """
    operation, name = getattr(args, "name", None), getattr(args, "ssh_url", None)
    if operation not in {"status", "enable", "disable"} or not name:
        die("usage: ./sb remote tailscale-ssh <status|enable|disable> <name> [--confirm] [--json]")
    entry = sr.get_remote(name)
    if not entry:
        die(f"no remote named '{name}'")
    enabled = _tailscale_ssh_enabled(entry)
    result = {"ok": True, "name": name, "enabled": enabled, "error": None}
    if operation == "status":
        result["status"] = "observed"
    else:
        wanted = operation == "enable"
        if enabled is not wanted and _target_is_on_tailnet(entry):
            die(f"tailscale_ssh_target_on_tailnet: '{name}' is reached over the tailnet, so this "
                "change would disturb its own connection; register a non-Tailscale SSH target first")
        if not _arg_true(args, "confirm"):
            result["status"] = f"already_{operation}d" if enabled is wanted else "planned"
        else:
            if enabled is not wanted:
                change = _tailscale_ssh_run(
                    entry, f"sudo -n tailscale set --ssh={'true' if wanted else 'false'}",
                    timeout=30, changes=True)
                if change.returncode != 0 or _tailscale_ssh_enabled(entry, changed=True) is not wanted:
                    die(f"tailscale_ssh_change_failed: could not {operation} Tailscale SSH")
            result.update(enabled=wanted,
                          status=f"{operation}d" if enabled is not wanted else f"already_{operation}d")
            if wanted:
                user = sr.remote_ssh_parts(entry)["target"].partition("@")[0]
                result["login"] = _tailscale_ssh_login(entry, user)
                if result["login"] == "denied":
                    result["required_rule"] = {"action": "accept", "src": ["YOUR_TAILSCALE_LOGIN"],
                                               "dst": ["autogroup:self"], "users": [user]}
    if as_json:
        print(json.dumps(result))
    else:
        ok(f"Tailscale SSH on '{name}': {result['status']}")
        if result.get("login") == "denied":
            info("this controller could not log in; add the tailnet rule shown by --json "
                 "and stop any `check` rule from matching this server")
        elif result.get("login") == "unknown":
            info("could not tell whether this controller can log in; check its route to the tailnet")


_MEMBER_ACCESS_FILE = "runtime/control-access.json"


def _member_access_setting(entry: dict, home: str) -> bool | None:
    """The owner's switch on the server: True (also when absent), False, or None if unreadable."""
    path = shlex.quote(f"{home}/{_MEMBER_ACCESS_FILE}")
    result = sr.ssh_run(entry, f"test ! -e {path} || cat {path}", timeout=15)
    if result.returncode != 0:
        return None
    if not (result.stdout or "").strip():
        return True
    try:
        document = json.loads(result.stdout)
    except ValueError:
        return None
    return isinstance(document, dict) and document.get("tailnet_members") is True


# Join and the member-access probe read /inventory only for its schema, but the
# server builds the whole dashboard snapshot (docker stats, an 8 s storage probe)
# before it answers: about 19 s on xspeed-dev with 16 stacks. 15 s timed out.
INVENTORY_ADMISSION_TIMEOUT = 60


def _member_access_probe(entry: dict) -> str:
    """What the live control service does with a tailnet node that sends no token."""
    probe = {key: value for key, value in entry.items() if key != "bearer_token"}
    probe["control_access"] = "tailnet"
    try:
        result = sr._remote_control_request(probe, "/inventory", timeout=INVENTORY_ADMISSION_TIMEOUT)
    except RuntimeError as exc:
        return "refused" if "HTTP 401" in str(exc) else "unknown"
    return "admitted" if result.get("inventory_schema") == 1 else "unknown"


def _cmd_tailnet_access(args, as_json: bool) -> None:
    """`sb remote tailnet-access <status|enable|disable> <name> [--confirm]`.

    On by default: the control service admits any node Tailscale resolves on
    its tailnet without the token, so `sb remote join` works for every member.
    `disable` restricts it to the token.
    """
    operation, name = getattr(args, "name", None), getattr(args, "ssh_url", None)
    if operation not in {"status", "enable", "disable"} or not name:
        die("usage: ./sb remote tailnet-access <status|enable|disable> <name> [--confirm] [--json]")
    entry = sr.get_remote(name)
    if not entry:
        die(f"no remote named '{name}'")
    if entry.get("control_transport") != "tailscale":
        die(f"tailnet member access needs a Tailscale control connection; '{name}' uses "
            f"{entry.get('control_transport') or 'none'}")
    if not entry.get('bearer_token') and not (entry.get('joined') is True
            and entry.get('control_access') == 'tailnet'):
        die('owner_service_context_unavailable: selected owner connection metadata is unavailable')
    home = sr.resolve_sandbox_home(entry)
    setting = _member_access_setting(entry, home)
    result = {"ok": True, "name": name, "setting": setting, "error": None}
    if operation == "status":
        result["status"] = "observed"
    else:
        wanted = operation == "enable"
        if not _arg_true(args, "confirm"):
            result["status"] = f"already_{operation}d" if setting is wanted else "planned"
        elif setting is wanted:
            result["status"] = f"already_{operation}d"
        else:
            target = shlex.quote(f"{home}/{_MEMBER_ACCESS_FILE}")
            runtime = shlex.quote(f"{home}/runtime")
            document = shlex.quote(json.dumps({"tailnet_members": wanted}))
            change = sr.ssh_run(entry, (
                f"umask 077 && mkdir -p {runtime} && tmp=$(mktemp {runtime}/.control-access.XXXXXX) "
                f"&& printf '%s\\n' {document} > \"$tmp\" && chmod 600 \"$tmp\" "
                f"&& mv -f \"$tmp\" {target}"), timeout=30)
            if change.returncode != 0 or _member_access_setting(entry, home) is not wanted:
                die(f"tailnet_access_change_failed: could not {operation} tailnet member access")
            result.update(setting=wanted, status=f"{operation}d")
    result["members"] = _member_access_probe(entry)
    if result["setting"] is True and result["members"] == "refused":
        result["next_step"] = (f"the control service on '{name}' predates tailnet member access; "
                               f"run `./sb remote service migrate {name} --confirm`")
    if as_json:
        print(json.dumps(result))
        return
    ok(f"tailnet member access on '{name}': {result['status']} "
       f"(setting {result['setting']}, members {result['members']})")
    if result.get("next_step"):
        info(result["next_step"])


def _tailnet_address(host: str) -> str:
    """A tailnet IP for a Tailscale IP or MagicDNS name; anything else is refused."""
    host = host.strip("[]")
    if _is_tailnet_ip(host):
        return host
    try:
        ipaddress.ip_address(host)
        literal = True
    except ValueError:
        literal = False
    if not literal:
        try:
            for *_rest, address in socket.getaddrinfo(host, None, socket.AF_INET):
                if _is_tailnet_ip(address[0]):
                    return address[0]
        except OSError:
            die(f"join_target_unresolved: could not resolve '{host}'; is Tailscale connected?")
    die(f"join_target_not_tailnet: '{host}' is not a Tailscale address; use the server's "
        "Tailscale IP or MagicDNS name")


def _first_ssh_login(target: str, port) -> str:
    """Probe one Tailnet-only session without user config, agent or key fallback."""
    try:
        parts = sr.remote_ssh_parts(target)
        entry = {'ssh': target + (f':{port}' if port else ''), 'joined': True, 'control_transport': 'tailscale',
                 'tailscale_host': parts['host']}
        argv = sr.ssh_command_args(entry, 'true', multiplex=False)
        argv[-2:-2] = ['-o', 'StrictHostKeyChecking=accept-new']
        login = subprocess.run(argv, capture_output=True, text=True,
                               timeout=30, check=False)
    except subprocess.TimeoutExpired as exc:
        # A timeout is not proof of a Tailnet policy denial; check mode is named.
        return "check_required" if tailnet_ssh.symptom(exc) == tailnet_ssh.CHECK_REQUIRED else "unknown"
    except (OSError, ValueError):
        return "unknown"
    if login.returncode == 0:
        return "ok"
    # The session ran only `true`, so its own refusal is the login's.
    return {tailnet_ssh.DENIED: "denied", tailnet_ssh.CHECK_REQUIRED: "check_required"}.get(
        tailnet_ssh.symptom(login), "unknown")


def _joined_profile_evidence(entry, evidence, requested):
    from sandbox.remote_runtime.join_profile import MACHINE_PROGRAM, adopt_join_profile
    from sandbox.hosting.front_door import nginx

    def machine_probe(record):
        result = sr.ssh_run(record, 'python3 -c ' + shlex.quote(MACHINE_PROGRAM), timeout=15)
        if result.returncode != 0:
            raise RuntimeError('joined_profile_identity_unavailable')
        return (result.stdout or '').strip()

    return adopt_join_profile(entry, evidence, requested,
                              machine_probe=machine_probe, nginx_probe=nginx.probe)


def _cmd_join(args, as_json: bool) -> None:
    """`sb remote join <name> <user>@<tailnet address or name>`: use a server someone else provisioned.

    Access comes from tailnet membership, so nothing secret is exchanged. It
    is on by default for Tailscale remotes unless the owner turned it off.
    """
    name, target = getattr(args, "name", None), getattr(args, "ssh_url", None)
    if not name or not target:
        die("usage: ./sb remote join <name> <user>@<tailnet address or MagicDNS name>")
    try:
        name = sr.validate_remote_name(name)
        parts = sr.remote_ssh_parts(target)
    except ValueError as exc:
        die(str(exc))
    user, separator, host = parts["target"].rpartition("@")
    if not separator or not user:
        die("join needs the server account too, for example alim@server.tailnet.ts.net")
    if parts.get('port') not in (None, 22):
        die('tailnet_ssh_target_unavailable: Tailscale SSH uses the selected Linux account on port22; no key-based SSH fallback is attempted')
    if sr.get_remote(name, adopt_joined=False):
        die(f"remote_exists: '{name}' is already registered here; pick another name or run "
            f"`./sb remote remove {name}` first")
    address = _tailnet_address(host)
    port = sr.DEFAULT_MCP_PORT
    ssh = f"{user}@{address}" + (f":{parts['port']}" if parts.get("port") else "")
    entry = {"ssh": ssh, "control_transport": "tailscale", "control_url": f"http://{address}:{port}",
             "tailscale_host": address, "mcp_port": port, "control_access": "tailnet",
             "provisioned": True, "joined": True}
    try:
        inventory = sr._remote_control_request(entry, "/inventory", timeout=INVENTORY_ADMISSION_TIMEOUT)
    except RuntimeError as exc:
        if 'HTTP 401' in str(exc) or 'HTTP 403' in str(exc):
            die('remote_access_denied: the control service denied the HTTP request')
        die('joined_metadata_unavailable: HTTP control admission could not be observed; unavailable transport evidence is not a permission denial')
    if type(inventory.get("inventory_schema")) is not int or inventory['inventory_schema'] != 1:
        die('joined_metadata_unavailable: the control inventory capability is unavailable')
    from sandbox.remote_runtime.join_identity import discover_join_identity
    try:
        entry.update(discover_join_identity(name, entry, sr.remote_host_memory_request))
    except (RuntimeError, ValueError) as exc:
        die(f"joined_metadata_unavailable: authenticated service identity is unavailable ({exc})")
    ssh_login = _first_ssh_login(f"{user}@{address}", parts.get("port"))
    requested_profile = _arg_str(args, 'front_door')
    if requested_profile is not None and ssh_login != 'ok' and requested_profile != 'nginx':
        die('joined_profile_unsupported: joined profile adoption supports explicit nginx only')
    if requested_profile is not None and ssh_login == 'ok':
        try:
            entry.update(_joined_profile_evidence(entry, entry, requested_profile))
        except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as exc:
            die(f'joined_profile_unavailable: HTTP control admitted but front-door metadata is unproven ({exc})')
    if requested_profile is not None and ssh_login != 'ok':
        # Control admission is the permission. Without SSH the registration
        # is still recorded, with the request kept apart from the proven
        # `front_door`; the first lookup after SSH works proves it.
        from sandbox.remote_runtime.join_profile import REQUESTED_PROFILE
        entry[REQUESTED_PROFILE] = requested_profile
    sr.put_remote(name, _expected=None, **entry)
    ssh_access = {"ok": "admitted", "denied": "denied",
                  "check_required": "check_required"}.get(ssh_login, "unavailable")
    result = {"ok": True, "name": name, "status": "joined", "ssh": ssh,
              "control_url": entry["control_url"], "ssh_login": ssh_login,
              "ssh_access": {"state": ssh_access, "transport": "tailscale"},
              "front_door": entry.get("front_door"),
              "front_door_requested": entry.get("front_door_requested"), "error": None}
    if ssh_login != "ok":
        result["needs_ssh"] = tailnet_ssh.NEEDS_SSH
        result["ssh_check"] = tailnet_ssh.check_command(entry)
        result["next_step"] = (
            f"Control access works now (`sb remote service status {name}`). Tailscale SSH as {user} is "
            + {"denied": "refused by the server's tailnet SSH policy",
               "check_required": "waiting for a Tailscale check (finish the browser check it opens)",
               }.get(ssh_login, "unavailable")
            + f"; {tailnet_ssh.NEEDS_SSH} need it"
            + (" and the nginx front-door profile is recorded on first use after it works"
               if requested_profile is not None else "")
            + f". Check: `{result['ssh_check']}`; no rejoin is needed once it succeeds.")
    if as_json:
        print(json.dumps(result))
        return
    ok(f"joined '{name}' at {address}; authenticated control identity recorded")
    if ssh_login != "ok":
        info(result["next_step"])


def _cmd_remove(args, as_json: bool) -> None:
    name = _require_name(args)
    if getattr(args, "dry_run", False) is True:
        registered = sr.get_remote(name, adopt_joined=False) is not None
        result = {"ok": True, "name": name, "removed": False, "dry_run": True,
                  "would_remove": registered, "error": None}
        if as_json:
            print(json.dumps(result))
        elif registered:
            info(f"dry run: would forget remote '{name}' locally; nothing changed")
        else:
            info(f"dry run: no remote named '{name}' is registered")
        return
    existed = sr.remove_remote(name)
    result = {"ok": True, "name": name, "removed": existed, "error": None}
    if as_json:
        print(json.dumps(result))
        return
    if existed:
        ok(f"forgot remote '{name}' locally — any instance already running on "
           f"that VPS is UNAFFECTED; tear it down there yourself if you no "
           f"longer need it")
    else:
        info(f"no remote named '{name}' was registered")


def _normalize_runtime_source_upload_timeout(value: object) -> int:
    if (type(value) is not int
            or not 1 <= value <= _RUNTIME_SOURCE_UPLOAD_TIMEOUT_MAX):
        raise ValueError(
            "runtime source upload timeout must be an integer from 1 to "
            f"{_RUNTIME_SOURCE_UPLOAD_TIMEOUT_MAX} seconds"
        )
    return value


def _runtime_source_upload_timeout_arg(args) -> int:
    values = vars(args) if hasattr(args, "__dict__") else {}
    value = values.get(
        "upload_timeout", _RUNTIME_SOURCE_UPLOAD_TIMEOUT_DEFAULT
    )
    return _normalize_runtime_source_upload_timeout(value)


# A note on this machine about the selected feature. The upload is the exact
# commit, so a change here never reaches a server.
_LOCAL_SELECTION_FILE = b".specify/feature.json"


def _without_local_selection(porcelain: bytes) -> bytes:
    """``git status --porcelain=v1 -z`` without a change to the feature selection file."""
    kept, renamed_from = [], False
    for entry in porcelain.split(b"\0"):
        if renamed_from or entry[3:] != _LOCAL_SELECTION_FILE or entry[:1] in (b"R", b"C"):
            kept.append(entry)
        renamed_from = not renamed_from and entry[:1] in (b"R", b"C")
    return b"\0".join(kept)


def _changed_paths(porcelain: bytes, limit: int = 5) -> str:
    """The first changed paths of ``git status --porcelain=v1 -z``, control characters quoted."""
    entries = iter(porcelain.decode(errors="replace").split("\0"))
    paths = []
    for entry in entries:
        if not entry:
            continue
        paths.append(json.dumps(entry[3:])[1:-1])
        if entry[0] in "RC":
            next(entries, None)  # the name before the rename
    more = f" and {len(paths) - limit} more" if len(paths) > limit else ""
    return ", ".join(paths[:limit]) + more


def _assert_clean_source_revision(source_revision: str) -> None:
    if re.fullmatch(r"[0-9a-f]{40}", source_revision) is None:
        raise RuntimeError("local Sandbox revision is unavailable or invalid")
    clean_env = {key: value for key, value in os.environ.items()
                 if not key.startswith("GIT_")}
    for argv, dirty_check in (
            (("git", "-C", str(ROOT), "rev-parse", "--verify", "HEAD"), False),
            (("git", "-C", str(ROOT), "status", "--porcelain=v1", "-z",
              "--untracked-files=all"), True)):
        try:
            result = subprocess.run(argv, capture_output=True, timeout=10, check=False,
                                    env=clean_env)
        except (OSError, subprocess.SubprocessError) as exc:
            raise RuntimeError("could not verify the local Sandbox source") from exc
        output = result.stdout or b""
        if isinstance(output, str):
            output = output.encode()
        if result.returncode != 0:
            raise RuntimeError("could not verify the local Sandbox source")
        if dirty_check:
            output = _without_local_selection(output)
        if dirty_check and output:
            raise RuntimeError(
                "local Sandbox source is dirty; refusing remote runtime upload. Changed: "
                + _changed_paths(output) + ". Commit or move these files, or run the same command "
                "from a clean Sandbox checkout (`git worktree add <dir> HEAD`)")
        if not dirty_check and output.decode(errors="replace").strip() != source_revision:
            raise RuntimeError("local Sandbox revision changed during remote runtime upload")


def _read_exact_source_file(source_revision: str, relative_path: str) -> bytes:
    if (re.fullmatch(r"[0-9a-f]{40}", source_revision) is None
            or relative_path not in {"scripts/install-remote.sh"}):
        raise RuntimeError("exact Sandbox source file identity is invalid")
    clean_env = {key: value for key, value in os.environ.items()
                 if not key.startswith("GIT_")}
    try:
        result = subprocess.run(
            ("git", "-C", str(ROOT), "show", f"{source_revision}:{relative_path}"),
            capture_output=True, timeout=10, check=False, env=clean_env)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError("could not read the exact Sandbox source file") from exc
    if result.returncode != 0 or not result.stdout:
        raise RuntimeError("could not read the exact Sandbox source file")
    return result.stdout if isinstance(result.stdout, bytes) else result.stdout.encode()


def _upload_runtime_source(
        remote_or_target: dict | str, *, source_revision: str,
        upload_timeout: int = _RUNTIME_SOURCE_UPLOAD_TIMEOUT_DEFAULT,
) -> dict[str, str]:
    """Stage one clean exact Git object without reading mutable worktree bytes."""
    upload_timeout = _normalize_runtime_source_upload_timeout(upload_timeout)
    _assert_clean_source_revision(source_revision)
    runtime_revision = sr._remote_mcp_runtime_revision()
    if re.fullmatch(r"[0-9a-f]{24}", runtime_revision) is None:
        raise RuntimeError("local Sandbox runtime record revision is invalid")
    archive_cmd = (
        "git", "-C", str(ROOT), "archive", "--format=tar.gz", source_revision,
        "--", ".",
        *(f":(exclude,top,literal){path}"
          for path in _RUNTIME_SOURCE_ARCHIVE_EXCLUDES),
    )
    print(
        f"staging exact Sandbox runtime source {source_revision} archive "
        f"(bounded {_RUNTIME_SOURCE_PACKAGE_TIMEOUT}s)...",
        file=sys.stderr,
    )
    try:
        archive_res = subprocess.run(
            archive_cmd, capture_output=True,
            timeout=_RUNTIME_SOURCE_PACKAGE_TIMEOUT, check=False,
            env={key: value for key, value in os.environ.items()
                 if not key.startswith("GIT_")},
        )
    except subprocess.TimeoutExpired as exc:
        raise RemoteRuntimeSourceTimeout(
            "runtime source packaging timed out after "
            f"{_RUNTIME_SOURCE_PACKAGE_TIMEOUT}s; the remote was not contacted"
        ) from exc
    if archive_res.returncode != 0:
        raise RuntimeError(
            f"could not package the local sandbox runtime: "
            f"{archive_res.stderr.decode(errors='replace').strip()[:500]}"
        )
    archive = archive_res.stdout or b""
    # Recheck after packaging and before first remote contact. The archive is
    # already bound to the immutable object, while this guard rejects a dirty
    # or moved controller checkout rather than mislabelling operator intent.
    _assert_clean_source_revision(source_revision)
    excludes = tuple(f":(exclude,top,literal){path}" for path in _RUNTIME_SOURCE_ARCHIVE_EXCLUDES)
    fetch_url = _runtime_source_fetch_url()
    if fetch_url is not None:
        # The remote fetches the exact commit itself (read-only, anonymous
        # HTTPS) and must produce the byte-identical uncompressed archive; a
        # slow controller uplink then carries nothing. Any failure before
        # publication falls back to the upload.
        plain = subprocess.run(
            ("git", "-C", str(ROOT), "archive", "--format=tar", source_revision, "--", ".",
             *excludes), capture_output=True, timeout=_RUNTIME_SOURCE_PACKAGE_TIMEOUT,
            check=False, env={key: value for key, value in os.environ.items()
                              if not key.startswith("GIT_")})
        if plain.returncode == 0 and plain.stdout:
            print(f"asking the remote to fetch {source_revision} from {fetch_url} "
                  "(bounded 300s)...", file=sys.stderr)
            try:
                return _stage_runtime_source(
                    remote_or_target, source_revision=source_revision,
                    runtime_revision=runtime_revision,
                    digest=hashlib.sha256(plain.stdout).hexdigest(), archive=None,
                    fetch=(fetch_url, excludes), timeout=300)
            except (RemoteRuntimeSourceIndeterminate, RemoteRuntimeSourceTimeout):
                # A timed-out fetch may still publish its stage: inspect first.
                raise
            except RuntimeError as exc:
                print(f"remote fetch unavailable ({exc}); uploading instead", file=sys.stderr)
    return _stage_runtime_source(
        remote_or_target, source_revision=source_revision, runtime_revision=runtime_revision,
        digest=hashlib.sha256(archive).hexdigest(), archive=archive, fetch=None,
        timeout=upload_timeout)


def _runtime_source_fetch_url() -> str | None:
    """Anonymous HTTPS URL of this checkout's GitHub origin, or None."""
    if os.environ.get("SANDBOX_RUNTIME_SOURCE_FETCH", "1") == "0":
        return None
    try:
        result = subprocess.run(("git", "-C", str(ROOT), "remote", "get-url", "origin"),
                                capture_output=True, text=True, timeout=10, check=False,
                                env={key: value for key, value in os.environ.items()
                                     if not key.startswith("GIT_")})
    except (OSError, subprocess.SubprocessError):
        return None
    url = result.stdout if result.returncode == 0 else ""
    url = (url.decode(errors="replace") if isinstance(url, bytes) else str(url or "")).strip()
    match = (re.fullmatch(r"git@github\.com:([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?", url)
             or re.fullmatch(r"(?:ssh://git@|https://)github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?", url))
    if match is None:
        return None
    return f"https://github.com/{match.group(1)}/{match.group(2)}.git"


def _runtime_source_fetch_shell(url: str, source_revision: str, excludes) -> str:
    """Remote shell writing the exact commit's plain tar archive to ``$archive``."""
    git = ("GIT_TERMINAL_PROMPT=0 GIT_ASKPASS=/bin/false git -c credential.helper= "
           "-c protocol.allow=never -c protocol.https.allow=always -c core.hooksPath=/dev/null")
    return (
        "cache=\"$temporary/source.git\"; git init --quiet --bare \"$cache\"; "
        f"{git} -C \"$cache\" fetch --quiet --no-tags --depth=1 {shlex.quote(url)} "
        f"{source_revision} </dev/null; "
        f"test \"$(git -C \"$cache\" rev-parse --verify {source_revision}^{{commit}})\" = {source_revision}; "
        f"git -C \"$cache\" archive --format=tar {source_revision} -- . "
        + " ".join(shlex.quote(item) for item in excludes) + " > \"$archive\"; "
        "rm -rf -- \"$cache\"; "
    )


def _stage_runtime_source(remote_or_target, *, source_revision: str, runtime_revision: str,
                          digest: str, archive: bytes | None, fetch, timeout: int) -> dict[str, str]:
    """Publish one verified stage from uploaded bytes or a remote exact fetch."""
    archive_digest = digest
    stage_name = f".sb-src-stage-{source_revision[:12]}-{uuid.uuid4().hex}"
    stage_receipt = json.dumps({"schema_version": 1, "source_revision": source_revision,
                                "runtime_revision": runtime_revision,
                                "archive_digest": f"sha256:{archive_digest}"},
                               sort_keys=True, separators=(",", ":"))
    remote_cmd = (
        "set -eu; umask 077; phase=preflight; temporary=; stage=; publish_identity=; "
        "finish() { rc=$?; trap - EXIT; "
        "if [ \"$phase\" = publish ] && [ \"$rc\" -eq 75 ]; then :; "
        "elif [ \"$phase\" = publish ] && [ \"$rc\" -eq 74 ]; then "
        "if python3 -c " + shlex.quote(_RUNTIME_SOURCE_CLEANUP_PROGRAM) + " \"$temporary\" \"$stage\" \"$publish_identity\"; then temporary=; else rc=75; fi; "
        "elif [ -n \"$temporary\" ]; then rm -rf -- \"$temporary\" || :; fi; "
        "if [ \"$rc\" -ne 0 ]; then printf 'SB_RUNTIME_UPLOAD_ERROR phase=%s code=%s\\n' \"$phase\" \"$rc\" >&2; fi; "
        "exit \"$rc\"; }; trap finish EXIT; "
        "sandbox_home=${SANDBOX_HOME:-$HOME/sandbox}; "
        "mkdir -p \"$sandbox_home\"; test -d \"$sandbox_home\"; test ! -L \"$sandbox_home\"; "
        "python3 -c 'import os,stat,sys; i=os.lstat(sys.argv[1]); "
        "raise SystemExit(0 if stat.S_ISDIR(i.st_mode) and i.st_uid==os.geteuid() "
        "and not stat.S_IMODE(i.st_mode)&2 else 69)' \"$sandbox_home\"; "
        f"stage_name={shlex.quote(stage_name)}; expected_digest={archive_digest}; "
        "stage=$sandbox_home/$stage_name; test ! -e \"$stage\"; "
        "temporary=$(mktemp -d \"$sandbox_home/.sb-src-stage-tmp.XXXXXX\"); phase=receive; "
        "archive=$temporary/archive.tar.gz; "
        + ("cat > \"$archive\"; " if fetch is None else _runtime_source_fetch_shell(
            fetch[0], source_revision, fetch[1])) +
        "phase=digest; "
        "actual=$(python3 -c 'import hashlib,sys; print(hashlib.sha256(open(sys.argv[1],\"rb\").read()).hexdigest())' \"$archive\"); "
        "test \"$actual\" = \"$expected_digest\"; mkdir -m 0700 \"$temporary/tree\"; "
        "phase=extract; "
        "python3 -c " + shlex.quote(_RUNTIME_SOURCE_EXTRACTION_PROGRAM) + " \"$archive\" \"$temporary/tree\"; "
        "phase=validate; "
        "rm -f -- \"$archive\"; test -f \"$temporary/tree/sb\"; "
        "test ! -L \"$temporary/tree/sb\"; "
        "test -f \"$temporary/tree/sandbox/hosting/images/staging_helper.py\"; "
        "phase=receipt; printf '%s' " + shlex.quote(stage_receipt) + " > \"$temporary/receipt.json\"; "
        "chmod 0600 \"$temporary/receipt.json\"; "
        "python3 -c 'import os,sys; fd=os.open(sys.argv[1],os.O_RDONLY); os.fsync(fd); os.close(fd)' "
        "\"$temporary/receipt.json\"; "
        "phase=publish; publish_identity=$(python3 -c 'import os,sys; i=os.lstat(sys.argv[1]); print(f\"{i.st_dev}:{i.st_ino}\")' \"$temporary\"); "
        "python3 -c " + shlex.quote(_RUNTIME_SOURCE_PUBLISH_PROGRAM) + " \"$temporary\" \"$stage\"; "
        "temporary=; phase=complete; trap - EXIT; "
    )
    if archive is not None:
        print(
            "runtime source archive ready "
            f"({len(archive)} bytes); uploading to remote "
            f"(bounded {timeout}s)...",
            file=sys.stderr,
        )
    try:
        ssh_res = sr.ssh_process(
            remote_or_target, remote_cmd, input_data=archive if archive is not None else b"",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise RemoteRuntimeSourceTimeout(
            "runtime source upload timed out after "
            f"{timeout}s; remote completion is unknown; "
            "inspect the remote before retrying"
        ) from exc
    if ssh_res.returncode != 0:
        detail = (ssh_res.stderr or ssh_res.stdout or b"").decode(errors="replace")
        marker = re.search(
            r"SB_RUNTIME_UPLOAD_ERROR phase=(preflight|receive|digest|extract|validate|receipt|publish) code=([0-9]{1,3})(?:\n|$)",
            detail[:2000],
        )
        phase = marker.group(1) if marker else "remote"
        code = marker.group(2) if marker else str(max(1, min(255, abs(ssh_res.returncode))))
        if phase == "publish" and code == "75":
            raise RemoteRuntimeSourceIndeterminate(
                "runtime source publication cleanup is indeterminate; "
                f"stage_id={stage_name}; inspect the remote before retrying"
            )
        raise RuntimeError(
            f"could not upload sandbox runtime: phase={phase} code={code}"
        )
    return {"stage_name": stage_name, "source_revision": source_revision,
            "runtime_revision": runtime_revision,
            "archive_digest": f"sha256:{archive_digest}", "receipt": stage_receipt}


def _arg_str(args, name: str) -> str | None:
    value = getattr(args, name, None)
    return value if isinstance(value, str) and value.strip() else None


def _arg_true(args, name: str) -> bool:
    return getattr(args, name, None) is True


def _choose_control_transport(args, as_json: bool) -> str:
    explicit = _arg_str(args, "control")
    if explicit in {"https", "tailscale"}:
        return explicit
    if as_json or _arg_true(args, "yes") or not sys.stdin.isatty():
        return "tailscale"
    ans = input("Use Tailscale private control plane? [Y/n] ")
    return "https" if ans.strip().lower() in {"n", "no"} else "tailscale"


def _ssh_host(ssh_target: str) -> str:
    return sr.ssh_host(ssh_target)


def _control_host(args, entry: dict, ssh_target: str, as_json: bool) -> str:
    host = _arg_str(args, "control_host") or entry.get("control_host")
    if isinstance(host, str) and host.strip():
        return host.strip()
    if as_json or _arg_true(args, "yes") or not sys.stdin.isatty():
        die("public HTTPS control requires --control-host, e.g. "
            "`./sb remote provision myvps --control-host sandbox.example.com`")
    default = _ssh_host(ssh_target)
    prompt = f"Public HTTPS hostname for this remote [{default}]: "
    entered = input(prompt).strip()
    return entered or default


def _front_door_provision_preflight(name: str, entry: dict, control_transport: str,
                                    public_host: str | None) -> None:
    """Refuse before any change when the front door cannot take this provision."""
    from sandbox.hosting.front_door import FrontDoorError, front_door_mode
    from sandbox.hosting.front_door import nginx as nginx_edge
    try:
        mode = front_door_mode(entry)
    except FrontDoorError as exc:
        die(str(exc))
    if mode == "nginx":
        declared = [public_host] if control_transport == "https" and public_host else []
        own = nginx_edge.route_file(f"mcp-{public_host}") if declared else None
        try:
            nginx_edge.preflight(entry, declared=declared, own_file=own)
        except (FrontDoorError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
            die(f"provisioning '{name}' refused before any change: "
                f"{sr.redact_ssh_connection(str(exc), entry)}")
        return
    if control_transport != "https":
        return
    # Caddy is about to be installed: a foreign web server on 80/443 must
    # block that before anything changes. Sandbox's own Caddy is never foreign.
    try:
        facts = nginx_edge.probe(entry)
    except (FrontDoorError, RuntimeError, OSError, subprocess.SubprocessError):
        return
    foreign = nginx_edge.foreign_listeners(facts)
    if foreign:
        owners = sorted({proc for row in foreign for proc in row.get("processes") or []})
        ports = sorted({row.get("port") for row in foreign})
        die(f"front_door_foreign_listener: {', '.join(owners)} already listens on port(s) "
            f"{', '.join(ports)} of '{name}'; Sandbox will not install Caddy beside it. "
            f"If that web server should stay the front door, re-run with `--front-door nginx`.")


def _cmd_edge(args, as_json: bool) -> None:
    from sandbox.hosting.front_door import FrontDoorError, front_door_mode, manifest_summary
    from sandbox.hosting.front_door import nginx as nginx_edge
    name = _require_name(args)
    entry = sr.get_remote(name)
    if not entry:
        die(f"no remote named '{name}'")
    try:
        mode = front_door_mode(entry)
    except FrontDoorError as exc:
        die(str(exc))
    route = _arg_str(args, "remove_route")
    if mode != "nginx":
        if route:
            die(f"remote '{name}' uses the {mode} front door; --remove-route applies to nginx remotes")
        data = {"ok": True, "name": name, "mode": mode, "front_doors": manifest_summary()}
        print(json.dumps(data, sort_keys=True) if as_json else f"{name}: front door {mode}")
        return
    if route:
        if route.startswith("coverage-") or nginx_edge.is_coverage_fallback_file(nginx_edge.route_file(route)):
            die("this route is the zone coverage fallback; removing it is not available yet")
        if route.startswith("wildcard-"):
            die("this name is the remote's shared wildcard certificate; every "
                "cloudflare.dns: wildcard route uses it, so it is never removed here")
        if not _arg_true(args, "confirm"):
            die("removing a Sandbox nginx route is protected; re-run with --confirm")
        try:
            data = {"ok": True, "name": name, "mode": mode,
                    **nginx_edge.remove_route_and_certificates(entry, route)}
        except (FrontDoorError, ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
            die(sr.redact_ssh_connection(str(exc), entry))
        print(json.dumps(data, sort_keys=True) if as_json else
              f"removed {data['file']} from '{name}'")
        return
    try:
        report = nginx_edge.status(entry)
    except (FrontDoorError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
        die(sr.redact_ssh_connection(str(exc), entry))
    healthy = (report["nginx_active"] and report["config_valid"] and report.get("config_dump_ok") is not False
               and report.get("includes_conf_d") is not False
               and not report["unloaded_routes"]
               and not report["conflicts"] and not report["certificate_problems"])
    data = {"ok": True, "name": name, "healthy": healthy, **report}
    if as_json:
        print(json.dumps(data, sort_keys=True))
        return
    print(f"{name}: front door nginx {report['nginx_version'] or '?'} "
          f"({'active' if report['nginx_active'] else 'INACTIVE'}, "
          f"config {'valid' if report['config_valid'] else 'INVALID'})")
    if report.get("config_dump_ok") is False:
        print("  nginx -T failed. Includes and hostname conflicts are unknown.")
    elif report.get("includes_conf_d") is False:
        print("  the Sandbox route directory is not included")
    for row in report["routes"]:
        loaded = {True: "loaded", False: "NOT LOADED", None: "unknown"}[row.get("loaded")]
        fallback_tag = " (coverage fallback)" if row.get("coverage_fallback") else ""
        print(f"  {row['file']}: {loaded}{fallback_tag}; hosts {', '.join(row.get('hostnames') or [])}")
        for cert in row.get("certificates") or []:
            print(f"    cert {cert.get('issuer', '?')}: expires {cert.get('not_after') or 'missing'}")
    for item in report["conflicts"]:
        print(f"  conflict: {item['hostname']} also served by {item['file']} ({item['owner']})")
    for problem in report["certificate_problems"]:
        print(f"  problem: {problem}")


def _cmd_coverage(args, as_json: bool) -> None:
    """`./sb remote coverage <name> --zone <zone> [--plan | --confirm --plan-digest D | --json]`
    -- inspect, plan, or enable wildcard zone coverage on a remote front door (spec 070)."""
    name = _require_name(args)
    entry = sr.get_remote(name)
    if not entry:
        die(f"no remote named '{name}'")
    zone = getattr(args, "zone", None)
    if not zone:
        die("usage: ./sb remote coverage <name> --zone <zone> [options]")

    # Refuse Stage 3 operations in Stage 1
    for flag, name_str in [
        ("disable", "disable"),
        ("repair", "repair"),
        ("renew_certificate", "renew-certificate"),
        ("remove_fallback", "remove-fallback"),
        ("release_dependent", "release-dependent"),
    ]:
        if getattr(args, flag, None):
            die(f"{name_str} is not available yet (Stage 3)")

    is_enable = bool(getattr(args, "enable", False))
    is_confirm = bool(getattr(args, "confirm", False))
    stop_before_publish = bool(getattr(args, "stop_before_publish", False))
    resume = bool(getattr(args, "resume", False))
    plan_digest = getattr(args, "plan_digest", None)

    from sandbox.hosting.zone_coverage.service import plan_enable, enable, status, compute_plan_digest
    from sandbox.hosting.zone_coverage import CoverageError
    from sandbox.hosting.front_door import FrontDoorError, require_capability, ZONE_COVERAGE

    try:
        require_capability(entry, ZONE_COVERAGE)
        if is_enable:
            if is_confirm:
                if not plan_digest:
                    die("--enable --confirm requires --plan-digest <digest>")
                plan = plan_enable(entry, zone)
                expected_digest = compute_plan_digest(plan)
                if expected_digest != plan_digest:
                    raise CoverageError("coverage_plan_stale", "plan digest does not match current state; re-run plan")
                if plan.get("resumable") and not resume:
                    raise CoverageError("coverage_operation_active", "operation has an expired lease; pass --resume to resume it")
                res = enable(entry, zone, plan, stop_before_publish=stop_before_publish, resume=resume)
                if as_json:
                    print(json.dumps({"ok": True, **res}, sort_keys=True))
                else:
                    print(f"Coverage enabled for {zone}: state={res['state']}")
                return
            else:
                plan = plan_enable(entry, zone)
                digest = compute_plan_digest(plan)
                plan["plan_digest"] = digest
                plan.pop("note", None)
                plan["older_checkouts"] = "From fallback install, every checkout without this feature refuses applies and control-route configuration under this zone."
                if as_json:
                    print(json.dumps({"ok": True, **plan}, sort_keys=True))
                else:
                    print(f"Plan to enable coverage for {zone} (digest: {digest}):")
                    print(f"  Current state: {plan['current_state']}")
                    print(f"  Records to create: {len(plan['records_to_create'])}")
                    print(f"  Exceptions: {len(plan['exceptions'])}")
                    print(f"  Note: {plan['older_checkouts']}")
                return
        else:
            res = status(entry, zone)
            if as_json:
                print(json.dumps({"ok": True, **res}, sort_keys=True))
            else:
                print(f"Coverage status for {zone}: state={res.get('state')} safe={res.get('safe')}")
    except Exception as exc:
        from sandbox.core._cloudflare import CloudflareError
        if isinstance(exc, CloudflareError):
            code = "coverage_zone_unavailable"
            msg = "Cloudflare provider request failed"
        elif isinstance(exc, (CoverageError, FrontDoorError)):
            code = getattr(exc, "code", "coverage_error")
            msg = str(exc)
        else:
            code = "coverage_error"
            msg = f"operation failed: {type(exc).__name__}"
        if as_json:
            print(json.dumps({"ok": False, "error": {"code": code, "message": msg}}, sort_keys=True))
            raise SystemExit(1)
        die(f"{code}: {msg}")


def _cmd_provision(args, as_json: bool) -> None:
    name = _require_name(args)
    entry = sr.get_remote(name)
    if not entry:
        die(f"no remote named '{name}' — register it first with "
            f"`./sb remote add {name} <ssh-connection>`")
    if entry.get('joined') is True and entry.get('control_access') == 'tailnet':
        die('remote_joined: Tailnet-only registrations use remote service migrate or remote up; '
            'provision cannot replace their transport or credentials')
    if entry.get("joined") and not _arg_true(args, "force"):
        die(f"remote_joined: '{name}' was added with `sb remote join`. Provisioning would "
            "reinstall its control service and lock out every other controller; ask its "
            "owner, or pass --force only if you are taking the server over")
    ssh_target = entry.get("ssh") or ""
    if not ssh_target:
        die(f"remote '{name}' has no ssh connection string configured")
    control_transport = _choose_control_transport(args, as_json)
    switching = (bool(entry.get("provisioned")) and entry.get("control_transport") == "https"
                 and control_transport == "tailscale")
    public_host = None
    if control_transport == "https":
        public_host = _control_host(args, entry, ssh_target, as_json)
    if not _arg_true(args, "confirm") and _arg_str(args, "front_door"):
        from sandbox.hosting.front_door import FrontDoorError, validate_mode
        try:
            validate_mode(_arg_str(args, "front_door"))
        except FrontDoorError as exc:
            die(str(exc))
    if not _arg_true(args, "confirm"):
        prior = _provision_log_summary(_latest_provision_log(name))
        result = {
            "ok": True, "name": name, "status": "planned", "provisioned": bool(entry.get("provisioned")),
            "control_transport": control_transport, "control_host": public_host,
            "data": {"requires_confirm": True, "action": "provision"}, "error": None,
        }
        if prior is not None:
            result["previous_provision_log"] = prior
        if switching:
            result["transport_switch"] = _transport_switch_plan(name, entry)
        if as_json:
            print(json.dumps(result))
        else:
            print(f"'{name}' provisioning is planned; re-run with --confirm to install and start its MCP service")
        return
    # Front-door selection and preflight refuse before any remote change.
    front_door = _checked_front_door(name, entry, _arg_str(args, "front_door"))
    if front_door is not None:
        entry = sr.put_remote(name, front_door=front_door)
    _front_door_provision_preflight(name, entry, control_transport, public_host)
    try:
        upload_timeout = _runtime_source_upload_timeout_arg(args)
    except ValueError as exc:
        die(str(exc))
    source_revision = _local_git_revision()
    _assert_clean_source_revision(source_revision)
    script = _read_exact_source_file(source_revision, "scripts/install-remote.sh")
    # bash -s reads the script from stdin; ssh_run's helper only runs a single
    # command string (no stdin piping), so transfer the exact committed script
    # inline as base64 over the SSH argument to avoid quoting issues.
    import base64
    encoded = base64.b64encode(script).decode()
    _invalidate_readiness(name, before=True)
    journal = _new_provision_log(name, control_transport)
    try:
        _record_provision_event(journal, "runtime_staging")
        staged_source = _upload_runtime_source(
            entry, source_revision=source_revision, upload_timeout=upload_timeout)
        _record_provision_event(journal, "runtime_staged")
    except (RuntimeError, subprocess.SubprocessError, OSError) as e:
        _record_provision_event(journal, "runtime_staging_failed", status="failed", detail=str(e))
        error_code = (f"{e.code}: " if isinstance(e, RemoteRuntimeSourceIndeterminate)
                      or getattr(e, "code", None) in {
                          "remote_jobs_active", "remote_jobs_gate_unavailable"} else "")
        die(f"{error_code}could not stage the sandbox runtime on '{name}': "
            f"{sr.redact_ssh_connection(str(e), entry)}")
    cmd = (
        f"echo {encoded} | base64 -d | "
        f"SANDBOX_CONTROL_TRANSPORT={shlex.quote(control_transport)} "
        "SANDBOX_DEFER_RUNTIME_ACTIVATION=1 "
        f"SANDBOX_RUNTIME_REVISION={shlex.quote(source_revision)} bash -s"
    )
    try:
        _record_provision_event(journal, "bootstrap_running")
        res = subprocess.run(
            sr.ssh_command_args(entry, cmd),
            capture_output=True, text=True, timeout=1800, check=False,
        )
    except (subprocess.SubprocessError, OSError) as e:
        _record_provision_event(journal, "bootstrap_interrupted", status="interrupted", detail=str(e))
        die(f"provisioning '{name}' failed: "
            f"{sr.redact_ssh_connection(str(e), entry)}")
    if res.returncode != 0:
        detail = sr.redact_ssh_connection(
            (res.stderr or res.stdout or "").strip()[:1000], entry
        )
        _record_provision_event(journal, "bootstrap_failed", status="failed", detail=detail)
        die(f"provisioning '{name}' failed: {detail}")
    _record_provision_event(journal, "bootstrap_complete")
    retired = None
    if switching:
        try:
            # Prove Tailscale is joined before stopping the working HTTPS control:
            # the installer succeeds without joining when no auth key is given.
            sr.resolve_tailscale_ip(entry)
            _record_provision_event(journal, "transport_switch_retiring_https_unit")
            retired = _retire_https_control_unit(entry)
        except (RuntimeError, subprocess.SubprocessError, OSError) as e:
            _record_provision_event(journal, "transport_switch_failed", status="failed", detail=str(e))
            die(f"could not switch '{name}' to Tailscale control: "
                f"{sr.redact_ssh_connection(str(e), entry)}")
    # A switch keeps the token: other controllers and clients already hold it.
    token = (entry.get("bearer_token") if switching else None) or sr.mint_bearer_token()
    port = sr.DEFAULT_MCP_PORT
    entry = sr.get_remote(name)
    try:
        _record_provision_event(journal, "control_service_starting")
        if control_transport == "tailscale":
            tailscale_ip = sr.resolve_tailscale_ip(entry)
            control_url = f"http://{tailscale_ip}:{port}"
            bind = tailscale_ip
            _assert_clean_source_revision(source_revision)
            applied = sr.start_remote_mcp_server(
                entry, bind, port, token, source_revision=source_revision,
                staged_source=staged_source)
            sr.put_remote(name, control_transport="tailscale",
                          control_url=control_url, tailscale_host=tailscale_ip,
                          mcp_port=port, bearer_token=token, provisioned=True,
                          capabilities=["job.exec", "job.execution-policy.v1", "job.acceptance-receipt.v1"],
                          mcp_service=applied["service"])
            _invalidate_readiness(name)
        else:
            control_url = f"https://{public_host}"
            sr.configure_https_proxy(entry, public_host, port)
            _assert_clean_source_revision(source_revision)
            applied = sr.start_remote_mcp_server(
                entry, "127.0.0.1", port, token, public_url=control_url,
                source_revision=source_revision, staged_source=staged_source)
            sr.put_remote(name, control_transport="https",
                          control_host=public_host, control_url=control_url,
                          mcp_port=port, bearer_token=token, provisioned=True,
                          capabilities=["job.exec", "job.execution-policy.v1", "job.acceptance-receipt.v1"],
                          mcp_service=applied["service"])
            _invalidate_readiness(name)
            tailscale_ip = None
    except (RuntimeError, ValueError, subprocess.SubprocessError, OSError) as e:
        _record_provision_event(journal, "control_service_failed", status="failed", detail=str(e))
        restored = ""
        if retired:
            restored = ("; the HTTPS control service was put back" if _restore_https_control_unit(entry, retired)
                        else f"; the HTTPS control unit is set aside at {retired} and could not be put back")
        die(f"could not start the remote MCP server on '{name}': "
            f"{sr.redact_ssh_connection(str(e), entry)}{restored}")
        return
    # The credential remains in the owner-only local secret store and is sent
    # to the remote only on stdin while its service credential file is created.
    # Do not return or print it: JSON output, terminals, and shell history are
    # all inappropriate credential transports.
    _record_provision_event(journal, "complete", status="complete")
    result = {"ok": True, "name": name, "provisioned": True,
             "control_transport": control_transport, "control_url": control_url,
             **({"transport_switch": _transport_switch_plan(name, entry)} if switching else {}),
             "tailscale_host": tailscale_ip, "mcp_port": port,
             "provision_log": _provision_log_summary(journal),
             "network_range": _network_range_hint(sr.get_remote(name) or entry), "error": None}
    if as_json:
        print(json.dumps(result))
    else:
        ok(f"'{name}' provisioned and its MCP server is reachable at {control_url}")
        print("  credential retained in the owner-only Sandbox secret store; "
              "see docs/remote-hosting.md for client configuration")
        if result["network_range"].get("state") == "proposed":
            print(f"  development range proposal: {result['network_range']['assign_command']}")


def _transport_switch_plan(name: str, entry: dict) -> dict:
    """What `provision --control tailscale` does to a remote that has public HTTPS control."""
    return {
        "from": "https", "to": "tailscale",
        "keeps_token": bool(entry.get("bearer_token")),
        "stops_and_sets_aside": sr.REMOTE_MCP_SERVICE,
        "backup_dir": "~/.sandbox/removed-units",
        "follow_up": [
            f"./sb remote rebind-host {name} --confirm",
            f"./sb remote edge {name} --remove-route <old control route> --confirm",
        ],
    }


_REMOVED_UNITS = "$HOME/.sandbox/removed-units"


def _retire_https_control_unit(entry: dict) -> str | None:
    """Stop and set aside the Sandbox-owned HTTPS control unit before a Tailscale one replaces it.

    Its ownership marker is proven against the recorded HTTPS registration, so a
    foreign unit is never touched. Returns the backup path, so a failed switch
    can put it back. Safe to rerun: a unit Sandbox already set aside, or one
    already serving Tailscale for this remote, needs nothing.
    """
    unit = sr.REMOTE_MCP_SERVICE
    status = sr.remote_mcp_service_status(entry)
    if status.get("probe_state", "complete") != "complete":
        raise RuntimeError(status.get("probe_error") or "remote_service_probe_unavailable")
    if status.get("ownership") == "missing":
        # Only an earlier switch's own backup proves the unit was retired by Sandbox.
        found = sr.ssh_run(entry, f"ls -1t {_REMOVED_UNITS}/{unit}.* 2>/dev/null | head -1", timeout=15)
        backup = (found.stdout or "").strip() if found.returncode == 0 else ""
        if not backup:
            raise RuntimeError("transport_switch_unit_missing: no control unit and no Sandbox backup "
                               "of one; check the server before switching")
        return backup
    if status.get("ownership") != "proven":
        address = sr.resolve_tailscale_ip(entry)
        port = entry.get("mcp_port") or sr.DEFAULT_MCP_PORT
        switched = sr.remote_mcp_service_status({
            **entry, "control_transport": "tailscale", "tailscale_host": address,
            "control_url": f"http://{address}:{port}"})
        if switched.get("ownership") == "proven":
            return
        raise RuntimeError("transport_switch_unit_not_owned: the existing control unit could not "
                           "be proven to be Sandbox's, so it was left untouched")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup = f"{_REMOVED_UNITS}/{unit}.{stamp}"
    res = sr.ssh_run(entry, (
        f"systemctl --user stop {unit} && systemctl --user disable {unit} && "
        f"umask 077 && mkdir -p {_REMOVED_UNITS} && "
        f"mv -f $HOME/.config/systemd/user/{unit} {backup} && systemctl --user daemon-reload"),
        timeout=60)
    if res.returncode != 0:
        raise RuntimeError("transport_switch_unit_not_retired: could not stop, disable and set "
                           "aside the HTTPS control unit")
    return backup


def _restore_https_control_unit(entry: dict, backup: str) -> bool:
    """Put a retired HTTPS control unit back and start it, after a failed switch."""
    unit = sr.REMOTE_MCP_SERVICE
    if not re.fullmatch(r"(\$HOME|/[A-Za-z0-9._/-]+)/\.sandbox/removed-units/"
                        + re.escape(unit) + r"\.\d{8}T\d{6}Z", backup or ""):
        return False
    res = sr.ssh_run(entry, (
        f"mv -f {backup} $HOME/.config/systemd/user/{unit} && systemctl --user daemon-reload && "
        f"systemctl --user enable --now {unit}"), timeout=60)
    return res.returncode == 0


def _cmd_up(args, as_json: bool) -> None:
    name = _require_name(args)
    entry = sr.get_remote(name)
    if not entry or not entry.get("provisioned"):
        die(f"remote '{name}' is not provisioned yet — run "
            f"`./sb remote provision {name}` first")
    control_transport = entry.get("control_transport") or (
        "tailscale" if entry.get("tailscale_host") else "https"
    )
    control_url = entry.get("control_url")
    port = entry.get("mcp_port") or sr.DEFAULT_MCP_PORT
    preserve_credentials = (entry.get('joined') is True
        and control_transport == 'tailscale' and entry.get('control_access') == 'tailnet')
    token = None if preserve_credentials else entry.get("bearer_token")
    if not token and not preserve_credentials:
        die('owner_service_context_unavailable: selected owner connection metadata is unavailable')
    if not _arg_true(args, "confirm"):
        result = {"ok": True, "name": name, "status": "planned",
                  "data": {"requires_confirm": True, "action": "start"}, "error": None}
        if as_json:
            print(json.dumps(result))
        else:
            print(f"'{name}' MCP service start is planned; re-run with --confirm")
        return
    try:
        observed = sr.remote_mcp_service_status(entry)
        if observed.get("probe_state", "complete") != "complete":
            raise RuntimeError(
                observed.get("probe_error") or "remote_service_probe_unavailable")
        if preserve_credentials:
            from sandbox.remote_runtime.owner_service import probe_joined_owner_service
            probe_joined_owner_service(entry, entry.get('tailscale_host'), int(port), sr.ssh_run)
        upload_timeout = _runtime_source_upload_timeout_arg(args)
        source_revision = _local_git_revision()
        _invalidate_readiness(name, before=True)
        staged_source = _upload_runtime_source(
            entry, source_revision=source_revision, upload_timeout=upload_timeout)
        if control_transport == "tailscale":
            tailscale_ip = entry.get("tailscale_host") or sr.resolve_tailscale_ip(entry)
            control_url = control_url or f"http://{tailscale_ip}:{port}"
            _assert_clean_source_revision(source_revision)
            plan = sr.migrate_remote_mcp_service(
                entry, tailscale_ip, int(port), token, confirm=True,
                legacy_pidfile=observed.get("legacy_pidfile") == "present",
                source_revision=source_revision,
                staged_source=staged_source,
                **({'preserve_credentials': True} if preserve_credentials else {}),
            )
            sr.put_remote(name, mcp_service=plan["service"])
            _invalidate_readiness(name)
        else:
            public_host = entry.get("control_host")
            if not public_host:
                die(f"remote '{name}' is missing its HTTPS control host — "
                    f"re-run `./sb remote provision {name} --control-host <host>`")
            control_url = control_url or f"https://{public_host}"
            sr.configure_https_proxy(entry, public_host, port)
            _assert_clean_source_revision(source_revision)
            plan = sr.migrate_remote_mcp_service(
                entry, "127.0.0.1", int(port), token, public_url=control_url,
                confirm=True, legacy_pidfile=observed.get("legacy_pidfile") == "present",
                source_revision=source_revision,
                staged_source=staged_source,
            )
            sr.put_remote(name, mcp_service=plan["service"])
            _invalidate_readiness(name)
    except (RuntimeError, ValueError, subprocess.SubprocessError, OSError) as e:
        error_code = (f"{e.code}: " if isinstance(e, RemoteRuntimeSourceIndeterminate)
                      or getattr(e, "code", None) in {
                          "remote_jobs_active", "remote_jobs_gate_unavailable"} else "")
        die(f"{error_code}could not start '{name}''s MCP server: "
            f"{sr.redact_ssh_connection(str(e), entry)}")
        return
    result = {"ok": True, "name": name, "control_transport": control_transport,
             "control_url": control_url, "mcp_port": port, "error": None}
    if as_json:
        print(json.dumps(result))
    else:
        ok(f"'{name}' MCP server is up at {control_url}")


def _cmd_down(args, as_json: bool) -> None:
    name = _require_name(args)
    entry = sr.get_remote(name)
    if not entry:
        die(f"no remote named '{name}'")
    if not _arg_true(args, "confirm"):
        result = {"ok": True, "name": name, "status": "planned",
                  "data": {"requires_confirm": True, "action": "stop"}, "error": None}
        if as_json:
            print(json.dumps(result))
        else:
            print(f"'{name}' MCP service stop is planned; re-run with --confirm")
        return
    try:
        sr.stop_remote_mcp_server(entry)
    except (RuntimeError, ValueError, subprocess.SubprocessError, OSError) as e:
        die(f"could not stop '{name}''s MCP server: "
            f"{sr.redact_ssh_connection(str(e), entry)}")
        return
    result = {"ok": True, "name": name, "error": None}
    if as_json:
        print(json.dumps(result))
    else:
        ok(f"'{name}' MCP server stopped — running WordPress instances there "
           f"are unaffected")


register({'remote': cmd_remote})
