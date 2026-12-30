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
from collections.abc import Mapping
from contextlib import contextmanager
import io
import threading
import time
from contextlib import redirect_stdout, redirect_stderr



from sandbox.core import (
    BASE, HERD_DB_HOST, HERD_DB_PASSWORD, HERD_DB_PORT, HERD_DB_USER,
    MCP_DIR, MCP_VENV, ROOT, SECRETS_ENV, WORDPRESS_LATEST_DOWNLOAD_ARGS,
    WORDPRESS_LATEST_DOWNLOAD_URL, _autologin_mu_plugin, _bridge_token_for,
    _convert_multisite, _core, _drop_stale_multisite_marker, _ensure_bridge_server,
    _ensure_declared_database, _ensure_litespeed_htaccess,
    _ensure_proxy_up,
    _herd_db_name, _instance_reachable, _is_herd_instance, _local_yaml,
    _pin_wp_constants_in_config, _remove_obsolete_builder_authoring_assets,
    _server_runtime, _tld, _web_services, _write_host_runtime_muplugins,
    _write_dl_cache_muplugin, _write_licensing_muplugin, _write_local_yaml,
    _write_mail_muplugin, _write_loopback_muplugin, _write_ondemand_muplugin,
    _write_snapshot_muplugin,
    active_project_file, compose, compose_file, die, ensure_instance, focus_file,
    announce_port_binding, info, instance_exposed_to_network, load_config, mcp_server_name, ok, plugins_dir,
    publish_hosts,
    proxy_available, proxy_start_lease, resolve_instances, run,
    save_local_app_password, stop_proxy_if_idle, local_runtime_selection,
    save_local_autologin_token, save_local_bridge_token, site_url, snapshots_dir,
    runtime_health_lines, wp_dir, wpcli, prepare_php_extension_runtime,
    php_extension_status, write_compose_files,
)

from sandbox.registry import register
from sandbox.application.context import (
    preflight_instance_capability, runtime_service, wordpress_runtime_dependencies,
)
from sandbox.commands._output import suppress_stdout
from sandbox.runtimes.base import OperationError, OperationRequest


_REMOTE_ENSURE_JSON_MAX_BYTES = 64 * 1024
_REMOTE_ENSURE_STDERR_INPUT_MAX_BYTES = 64 * 1024
_REMOTE_ENSURE_STDERR_MAX_BYTES = 2 * 1024


def _target_is_remote(target) -> bool:
    """Return whether target resolution selected the remote adapter."""
    return getattr(target, "kind", None) == "remote"


def _remote_ensure_reachability(remote_name: str, remote: dict) -> dict | None:
    """Refuse remote ensure before deploy when one bounded liveness probe fails."""
    from sandbox.core import _remote

    try:
        probe = _remote.check_reachable_diagnostic(remote)
    except (OSError, TypeError, ValueError, subprocess.SubprocessError):
        probe = {"reachable": False, "state": "probe_unavailable", "latency_ms": None}
    if probe.get("reachable") is True:
        return None
    state = probe.get("state")
    if not isinstance(state, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,31}", state):
        state = "unreachable"
    return {
        "ok": False,
        "error": {
            "code": "remote_unreachable",
            "message": (
                f"remote {remote_name!r} is unreachable ({state}); "
                "restore SSH reachability or retry with --local"
            ),
        },
        "reachability": {"state": state, "latency_ms": probe.get("latency_ms")},
        "target": {"remote": remote_name},
    }


def _remote_instance_unavailable(
    message: str,
    *,
    target: Mapping[str, object],
) -> dict | None:
    """Return a typed read-only result when the remote has no instance.

    A remote status observation must not turn a missing project instance into
    an implicit ensure/create request.  The co-located CLI still exits nonzero
    for this normal state, so normalize only its stable missing-instance
    diagnostic at the transport boundary.  Keep the remote path out of the
    public envelope; the selected workspace identity is sufficient evidence.
    """
    if not isinstance(message, str):
        return None
    normalized = " ".join(message.split()).lower()
    if "no sandbox instance for project directory" not in normalized:
        return None
    return {
        "ok": False,
        "status": "unavailable",
        "error": {
            "code": "remote_instance_unavailable",
            "message": "the selected remote workspace has no registered instance",
        },
        "feasibility": {
            "state": "blocked",
            "reason": "remote_instance_missing",
            "read_only": True,
            "mutation_required": True,
        },
        "observation": {
            "freshness": "unavailable",
            "source": "remote_status",
            "stale": True,
        },
        "target": dict(target),
    }


def _remote_ensure_document(stdout: object, *, redact: bool = True) -> tuple[dict | None, str]:
    """Parse one bounded ensure JSON object without accepting stream noise."""
    from sandbox.services.redaction import redact_structure

    if not isinstance(stdout, str) or not stdout.strip():
        return None, "remote_empty_output"
    if len(stdout.encode("utf-8")) > _REMOTE_ENSURE_JSON_MAX_BYTES:
        return None, "remote_output_too_large"

    def reject_non_finite(_value: str):
        raise ValueError("non-finite JSON constant")

    try:
        value = json.loads(stdout, parse_constant=reject_non_finite)
    except (TypeError, ValueError):
        return None, "remote_invalid_output"
    if not isinstance(value, Mapping):
        return None, "remote_invalid_output"
    if not redact:
        return dict(value), ""
    public = redact_structure(value)
    if not isinstance(public, Mapping):
        return None, "remote_invalid_output"
    return dict(public), ""


def _remote_ensure_stderr(stderr: object) -> str:
    """Return secondary, bounded stderr evidence without forwarding tracebacks."""
    from sandbox.services.redaction import redact_text

    if not isinstance(stderr, str) or not stderr.strip():
        return ""
    if "traceback (most recent call last):" in stderr.lower():
        return "remote stderr omitted (traceback)"
    if len(stderr.encode("utf-8")) > _REMOTE_ENSURE_STDERR_INPUT_MAX_BYTES:
        return "remote stderr omitted (oversized)"
    safe = " ".join(redact_text(stderr).split())
    encoded = safe.encode("utf-8")
    if len(encoded) > _REMOTE_ENSURE_STDERR_MAX_BYTES:
        safe = encoded[-_REMOTE_ENSURE_STDERR_MAX_BYTES:].decode(
            "utf-8", errors="replace"
        )
    return safe


def _remote_ensure_failure(result) -> dict:
    """Preserve a typed child failure and add transport evidence second."""
    termination_reason = getattr(result, "termination_reason", None)
    if termination_reason == "output_overflow" \
            or bool(getattr(result, "stdout_truncated", False)) \
            or bool(getattr(result, "stderr_truncated", False)):
        payload, parse_code = None, "remote_output_too_large"
    elif termination_reason == "timeout":
        payload, parse_code = None, "remote_timeout"
    else:
        payload, parse_code = _remote_ensure_document(getattr(result, "stdout", ""))
    if payload is not None:
        error = payload.get("error")
        code = error.get("code") if isinstance(error, Mapping) else None
        message = error.get("message") if isinstance(error, Mapping) else None
        if payload.get("ok") is not False \
                or not isinstance(code, str) \
                or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", code) \
                or not isinstance(message, str) \
                or not message.strip():
            payload = None
            parse_code = "remote_invalid_output"
    if payload is None:
        messages = {
            "remote_empty_output": "remote ensure returned no JSON output",
            "remote_output_too_large": (
                "remote ensure output exceeded the per-stream "
                f"{_REMOTE_ENSURE_JSON_MAX_BYTES}-byte limit; completion is unknown"
            ),
            "remote_timeout": "remote ensure timed out; completion is unknown",
            "remote_invalid_output": "remote ensure returned invalid JSON output",
            "remote_authentication_failed": "SSH reported an authentication failure; inspect the remote before retrying",
            "remote_unreachable": "SSH reported the remote as unreachable; inspect the remote before retrying",
            "remote_connection_lost": "the SSH connection ended unexpectedly; completion is unknown, inspect before retrying",
        }
        if getattr(result, "returncode", None) == 255 and parse_code not in (
            "remote_output_too_large",
            "remote_timeout",
        ):
            # 255 is SSH's own failure status. Only a typed child result above outranks it.
            from sandbox.core import _remote

            raw_stderr = getattr(result, "stderr", "") or ""
            if isinstance(raw_stderr, bytes):
                raw_stderr = raw_stderr.decode("utf-8", errors="replace")
            kind = _remote.classify_ssh_failure(str(raw_stderr))
            parse_code = {
                "authentication_failed": "remote_authentication_failed",
                "dns_failed": "remote_unreachable",
                "connection_refused": "remote_unreachable",
                "network_unreachable": "remote_unreachable",
            }.get(kind, "remote_connection_lost")
        payload = {
            "ok": False,
            "error": {
                "code": parse_code or "remote_invalid_output",
                "message": messages.get(
                    parse_code, "remote ensure returned invalid JSON output"
                ),
            },
        }
    payload["ok"] = False
    payload["exit_code"] = int(getattr(result, "returncode", 1) or 1)
    diagnostic = _remote_ensure_stderr(getattr(result, "stderr", ""))
    if diagnostic:
        payload["transport"] = {"stderr": diagnostic}
    return payload


_ADDRESS_POOL_EXHAUSTED = re.compile(
    r"address pools have been fully subnetted|could not find an available, "
    r"non-overlapping IPv4 address pool", re.IGNORECASE)


def _reclaim_empty_sandbox_networks() -> list[str]:
    """Remove Sandbox Compose networks that no container references.

    Only ``sandbox-*`` networks with zero attached containers, running or
    stopped, are removed; Compose recreates an instance's network on its next
    ``up``. Any Docker failure removes nothing more and returns what was done.
    """
    def docker(*argv: str, timeout: int = 20):
        return subprocess.run(["docker", *argv], capture_output=True, text=True,
                              timeout=timeout, check=False)
    removed: list[str] = []
    try:
        listed = docker("network", "ls", "--filter", "name=sandbox-",
                        "--format", "{{.Name}}")
        if listed.returncode != 0:
            return removed
        for name in listed.stdout.split():
            if not name.startswith("sandbox-"):
                continue
            users = docker("ps", "-aq", "--filter", f"network={name}")
            if users.returncode != 0 or users.stdout.strip():
                continue
            if docker("network", "rm", name).returncode == 0:
                removed.append(name)
    except (OSError, subprocess.SubprocessError):
        pass
    return removed


def _compose_up(
    instance: str,
    services: tuple[str, ...] | list[str],
    *,
    quiet: bool = False,
    json_output: bool = False,
    _pool_retry: bool = False,
    _network_retry: bool = False,
    _file_retry: bool = False,
) -> object:
    """Start one managed stack and classify stale-network failures.

    Compose normally streams its own diagnostics, but a missing network can
    leave an old container attached to a network ID that no longer exists.
    That case is retried once with ``--force-recreate``: Compose recreates the
    network and the containers, and volumes are kept.  A second failure gets a
    stable recovery code instead of a raw Docker message.  Every ``_*_retry``
    flag stays set across the other retries, so each recovery runs at most once.
    """
    recreate = ("--force-recreate",) if _network_retry else ()
    result = compose(
        "up", "-d", "--remove-orphans", *recreate, *services,
        instance=instance, check=False, capture=True,
    )
    returncode = getattr(result, "returncode", 0)
    if isinstance(returncode, bool) or not isinstance(returncode, int):
        returncode = 0
    if returncode == 0:
        if quiet:
            return result
        for stream, to_stderr in (
            (getattr(result, "stdout", ""), False),
            (getattr(result, "stderr", ""), True),
        ):
            if isinstance(stream, str) and stream:
                print(stream, end="" if stream.endswith("\n") else "\n",
                      file=sys.stderr if to_stderr else sys.stdout)
        return result

    output = "\n".join(
        value for value in (
            getattr(result, "stdout", ""), getattr(result, "stderr", ""),
        ) if isinstance(value, str) and value
    )
    if (not _file_retry and f"{instance}.yml" in output
            and "no such file" in output.lower() and not compose_file(instance).is_file()):
        # Another `sb` process with an older view of the instances can remove
        # this generated file between its rendering and this start.
        with _suppress_progress_stdout(json_output):
            write_compose_files(load_config())
        if compose_file(instance).is_file():
            if not json_output:
                info(f"The Compose file of instance {instance!r} was missing; rendered it again.")
            return _compose_up(instance, services, quiet=quiet, json_output=json_output,
                               _pool_retry=_pool_retry, _network_retry=_network_retry,
                               _file_retry=True)
    range_refusal = _range_refusal(output)
    if range_refusal is not None:
        code, message = range_refusal
        if json_output:
            print(json.dumps({
                "ok": False, "mutated": False, "command": "up", "instance": instance,
                "error": {"code": code, "message": message},
            }, sort_keys=True))
            raise SystemExit(returncode)
        die(f"{code}: {message}", code=returncode)
    if _ADDRESS_POOL_EXHAUSTED.search(output) and not _pool_retry:
        with _suppress_progress_stdout(json_output):
            removed = _reclaim_empty_sandbox_networks()
        if removed:
            if not json_output:
                info(f"Docker address pools were exhausted; removed {len(removed)} "
                     "unused Sandbox network(s) and retrying.")
            return _compose_up(instance, services, quiet=quiet, json_output=json_output,
                               _pool_retry=True, _network_retry=_network_retry,
                               _file_retry=_file_retry)
    if _ADDRESS_POOL_EXHAUSTED.search(output):
        message = (
            "docker_address_pools_exhausted: Docker has no free network address "
            "pool for instance " + repr(instance) + ", and no unused Sandbox "
            "network could be removed. Stop instances you do not need with "
            "`./sb down --instance <name>` (removes their containers and network, "
            "keeps data), or enlarge Docker's default-address-pools."
        )
        if json_output:
            print(json.dumps({
                "ok": False, "mutated": False, "command": "up", "instance": instance,
                "error": {"code": "docker_address_pools_exhausted",
                          "message": message.removeprefix("docker_address_pools_exhausted: ")},
                "recovery": {"command": "./sb down --instance <name>"},
            }, sort_keys=True))
            raise SystemExit(returncode)
        die(message, code=returncode)
    missing_network = re.search(r"\bnetwork\b[^\n]{0,240}\bnot found\b",
                                output, flags=re.IGNORECASE)
    if missing_network and not _network_retry:
        if not json_output:
            info(f"The Docker network for instance {instance!r} is missing; "
                 "recreating its containers once (volumes are kept).")
        return _compose_up(instance, services, quiet=quiet,
                           json_output=json_output, _pool_retry=_pool_retry,
                           _network_retry=True, _file_retry=_file_retry)
    if missing_network:
        quoted = shlex.quote(str(instance))
        message = (
            "stale_container_network: the managed Docker network for "
            f"instance {instance!r} is still missing after one container "
            "recreate; no volumes were removed. Recover this instance with: "
            f"./sb down --instance {quoted} && ./sb up --instance {quoted}"
        )
        if json_output:
            print(json.dumps({
                "ok": False,
                "mutated": True,
                "command": "up",
                "instance": instance,
                "error": {
                    "code": "stale_container_network",
                    "message": message.removeprefix("stale_container_network: "),
                },
                "recovery": {
                    "command": (
                        f"./sb down --instance {quoted} && "
                        f"./sb up --instance {quoted}"
                    ),
                },
            }, sort_keys=True))
            raise SystemExit(returncode)
        die(message, code=returncode)

    from sandbox.services.redaction import redact_text
    detail = " ".join(redact_text(output).split())
    if len(detail) > 500:
        detail = detail[:200] + " ... " + detail[-295:]
    suffix = f": {detail}" if detail else ""
    if json_output:
        print(json.dumps({
            "ok": False,
            "mutated": False,
            "command": "up",
            "instance": instance,
            "error": {
                "code": "compose_up_failed",
                "message": f"docker compose up failed with exit code {returncode}{suffix}",
            },
        }, sort_keys=True))
        raise SystemExit(returncode)
    die(f"docker compose up failed with exit code {returncode}{suffix}",
        code=returncode)


def _range_refusal(output: str) -> tuple[str, str] | None:
    """Spec 063: a range refusal or subnet collision as (code, message).

    ``compose()`` reports these itself, already subnet-free, and only on a
    host with ranges (a collision is Docker's overlap error on a granted
    subnet), so they are matched by their leading code.
    """
    for code in ("docker_network_subnet_exhausted", "range_network_collision",
                 "range_prepare_failed", "range_request_invalid"):
        if output.startswith(code + ": "):
            return code, output.removeprefix(code + ": ").strip()
    return None

def _emit_generic_up_failure(
    instance: str,
    code: object,
    message: object,
    *,
    runtime: str = "compose",
    mutated: bool = False,
    recovery: Mapping[str, object] | None = None,
    exit_code: object = None,
) -> None:
    """Emit one bounded, redacted generic-up failure and exit nonzero."""
    from sandbox.services.redaction import redact_structure, redact_text

    safe_code = (
        code if isinstance(code, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,63}", code)
        else "compose_up_failed"
    )
    fallback = ("RexEnv instance failed to start" if runtime == "rexenv"
                else "generic Compose instance failed to start")
    raw_message = message if isinstance(message, str) else fallback
    safe_message = " ".join(redact_text(raw_message).split())[:500]
    if not safe_message:
        safe_message = fallback
    payload = {
        "ok": False,
        "mutated": mutated,
        "command": "up",
        "instance": instance,
        "runtime": runtime,
        "error": {"code": safe_code, "message": safe_message},
    }
    if recovery is not None and isinstance(recovery.get("command"), str):
        payload["recovery"] = {"command": recovery["command"][:500]}
    public = redact_structure(payload)
    if not isinstance(public, Mapping):
        public = {
            "ok": False,
            "mutated": False,
            "command": "up",
            "instance": instance,
            "runtime": runtime,
            "error": {
                "code": "redaction_failed",
                "message": "startup failure could not be rendered safely",
            },
        }
    print(json.dumps(public, sort_keys=True))
    code_value = exit_code if isinstance(exit_code, int) and not isinstance(exit_code, bool) else 1
    raise SystemExit(max(1, min(code_value, 255)) if code_value > 0 else 1)


@contextmanager
def _suppress_progress_stdout(json_output: bool):
    """Keep helper progress out of the single-document JSON stdout contract."""
    if not json_output:
        yield
        return
    with suppress_stdout():
        yield


def _rexenv_start_stop(owner: Mapping, inst: str, operation: str, *,
                       json_output: bool = False) -> dict:
    """Start or stop a RexEnv instance's site through its backend, by the record."""
    from sandbox.application.context import rexenv_backend
    from sandbox.project_registry.lifecycle import project_writer
    with project_writer(owner["root"]):
        result = rexenv_backend().invoke(OperationRequest(
            owner["root"], operation, label=owner.get("label", "default"),
        ))
    if not result.ok:
        reason = result.data.get("reason") if isinstance(result.data.get("reason"), Mapping) else {}
        code = reason.get("code") or result.data.get("state")
        if json_output:
            _emit_generic_up_failure(inst, code, reason.get("message"), runtime="rexenv",
                                     mutated=result.data.get("mutated") is True)
        die(f"could not {operation} RexEnv instance '{inst}': "
            f"{code}: {reason.get('message') or ''}")
    return dict(result.data)


def cmd_up(cfg: dict, args) -> None:
    inst = args.resolved_instance
    json_output = bool(getattr(args, "json", False))
    owner = _core().registry_find_instance(inst)
    from sandbox.runtimes.rexenv.composition import is_rexenv_record
    if owner and is_rexenv_record(owner):
        data = _rexenv_start_stop(owner, inst, "start", json_output=json_output)
        # The start may have settled the binding; prefer what it returned.
        binding = data.get("binding") if isinstance(data.get("binding"), Mapping) else {}
        stored = owner.get("rexenv") if isinstance(owner.get("rexenv"), Mapping) else {}
        url = (binding.get("canonical_url") or owner.get("url")
               or stored.get("canonical_url") or "")
        if json_output:
            print(json.dumps({"ok": True, "command": "up", "instance": inst,
                              "runtime": "rexenv", "url": url}, sort_keys=True))
        else:
            ok(f"RexEnv: {url}")
        return
    if owner and owner.get("kind") == "compose":
        with proxy_start_lease(), _suppress_progress_stdout(json_output):
            result = runtime_service(cfg).invoke(OperationRequest(
                owner["root"], "start", label=owner.get("label", "default"),
            ))
            if (not isinstance(result, OperationError) and result.ok
                    and owner.get("domain")):
                # Spec 082: the proxy no longer restarts itself, so a start
                # brings a stopped, already-provisioned one back (no sudo).
                _ensure_proxy_up(cfg)
        if isinstance(result, OperationError):
            if json_output:
                _emit_generic_up_failure(inst, result.code, result.message)
            die(result.message)
        if not result.ok:
            error = result.data.get("error")
            error = error if isinstance(error, Mapping) else {}
            code = error.get("code", "compose_up_failed")
            message = error.get("message", "generic Compose instance failed to start")
            recovery = result.data.get("recovery")
            if json_output:
                _emit_generic_up_failure(
                    inst, code, message, mutated=result.data.get("mutated") is True,
                    recovery=recovery if isinstance(recovery, Mapping) else None,
                    exit_code=result.data.get("exit_code"),
                )
            die(str(message))
        url = result.data.get("url", "")
        if json_output:
            print(json.dumps({
                "ok": True,
                "command": "up",
                "instance": inst,
                "runtime": "compose",
                "url": url,
            }, sort_keys=True))
        else:
            ok(f"Generic Compose: {url}")
        return
    inst_cfg = resolve_instances(cfg)[inst]
    if inst_cfg.get("server") == "herd":
        # Host-served by Herd — nothing to boot; Herd serves linked sites
        # whenever it's running.
        if wp_dir(inst).exists():
            with _suppress_progress_stdout(json_output):
                _write_host_runtime_muplugins(inst)
                _remove_obsolete_builder_authoring_assets(inst)
        url = site_url(inst_cfg)
        if json_output:
            print(json.dumps({
                "ok": True,
                "command": "up",
                "instance": inst,
                "runtime": "herd",
                "url": url,
            }, sort_keys=True))
        else:
            ok(f"WordPress: {url}  (host-served by Herd)")
        return
    # Clean-URL routes are owned by the composed ingress/resolver lifecycle;
    # `up` never plans, applies or reloads them. It only starts the default
    # proxy when it is stopped and already provisioned (spec 082): the proxy
    # has no restart policy, so after an engine restart nothing else would.
    dom = inst_cfg.get("domain")
    clean_domain = bool(dom and dom.endswith(f".{_tld(inst_cfg)}"))
    # Reconcile the declared service set on every boot.  In particular, this
    # removes stale sidecars left behind after switching web-server modes
    # (for example an old nginx service), so repeated setup cannot accumulate
    # orphan containers.
    services = _web_services(inst_cfg.get("server", "nginx"), inst_cfg.get("object_cache"))
    if inst_cfg.get("php_extensions", inst_cfg.get("phpExtensions")) is not None:
        # The generated child images are local Sandbox build artifacts, not
        # registry images. Restore them from the persisted immutable plan
        # before Compose sees the project or it may try to pull those tags.
        try:
            prepare_php_extension_runtime(inst_cfg, inst_cfg.get("server", "nginx"))
        except (TypeError, ValueError, OSError, subprocess.SubprocessError) as exc:
            message = f"PHP extension image preparation failed: {exc}"
            if json_output:
                _emit_generic_up_failure(
                    inst, "php_extension_image_prepare_failed", message,
                    runtime="wordpress", mutated=False,
                )
            from sandbox.services.redaction import redact_text
            detail = " ".join(redact_text(str(exc)).split())[:500]
            die(f"php_extension_image_prepare_failed: {detail}")
    with proxy_start_lease():
        if json_output:
            _compose_up(inst, services, quiet=True, json_output=True)
        else:
            _compose_up(inst, services)
        announce_port_binding(inst, inst_cfg)
        if clean_domain:
            with _suppress_progress_stdout(json_output):
                _ensure_proxy_up(cfg)
    if inst_cfg.get("php_extensions", inst_cfg.get("phpExtensions")) is not None:
        # Verify the image that just started before any project/WP wiring is
        # allowed to run.  The probe is standalone PHP and does not touch the
        # database or uploads; a drift/missing/version error is therefore a
        # safe, actionable startup failure rather than a half-provisioned site.
        # If WordPress is not yet installed (e.g. bootstrap during ensure),
        # allow startup to proceed to installation and let ensure's post-install
        # gate perform the final verification.
        with _suppress_progress_stdout(json_output):
            extension_status = php_extension_status(inst_cfg, instance=inst)
        if extension_status and extension_status.get("drift", {}).get("state") != "ready":
            if wp_is_installed(inst):
                issues = extension_status.get("drift", {}).get("issues") or []
                detail = (issues[0].get("message")
                          if issues and isinstance(issues[0], dict)
                          else "PHP extension planes are not verified")
                die(f"PHP extension verification blocked: {detail}")
    # Re-assert the mail-capture mu-plugin on every up so it survives
    # down/up and any wp-content reset. Cheap + idempotent; only touches the
    # shared runtime bind-mount, which exists for any provisioned instance.
    if wp_dir(inst).exists():
        with _suppress_progress_stdout(json_output):
            _prepare_mu_plugin_directory(inst, capture=json_output)
            _write_mail_muplugin(inst)
            _write_loopback_muplugin(inst)
            _write_dl_cache_muplugin(inst)
            _write_ondemand_muplugin(inst)   # spec 010 — on-demand local plugin sourcing
            _write_host_runtime_muplugins(inst)  # specs 003/007 — host-file runtime tools
            _write_licensing_muplugin(inst)  # spec 013 — cross-instance Pro license activation
            _remove_obsolete_builder_authoring_assets(inst)
            # Re-apply the durable abilities enable-flag (spec 003 T003) so a user's
            # explicit on/off survives recreate / db-reset (which wipes the WP option,
            # default-on). Only touches wpcli when the mirror is explicitly set.
            try:
                from sandbox.core._provision import read_local_abilities_enabled
                _ab = read_local_abilities_enabled(inst)
                if _ab is not None:
                    wpcli(["option", "update", "sandbox_abilities_enabled", "1" if _ab else "0"],
                          instance=inst, check=False)
            except Exception:
                pass
            try:  # spec 004 — reap old background-job artifacts (>24h)
                from sandbox.commands.jobs import prune_jobs
                prune_jobs(inst)
            except Exception:
                pass
            # Re-assert the snapshot bridge mu-plugin + ensure the host bridge server
            # is running so Tools → Sandbox Snapshots works after a plain `up` (FR-014).
            # Mint the token if it's missing so `up` self-heals an instance whose
            # token was never created (or was dropped by an older apply, before the
            # _build_instance_block preservation fix). Not on herd (no bridge yet).
            if not _is_herd_instance(inst):
                _tok = _bridge_token_for(inst)
                if not _tok:
                    import secrets as _secrets
                    _tok = _secrets.token_hex(16)
                    save_local_bridge_token(_tok, instance=inst)
                _write_snapshot_muplugin(inst, _tok)
                _ensure_bridge_server()
    url = site_url(inst_cfg)
    mailpit_url = f"http://localhost:{inst_cfg['mailpit_port']}"
    if json_output:
        print(json.dumps({
            "ok": True,
            "command": "up",
            "instance": inst,
            "runtime": "wordpress",
            "url": url,
            "mailpit_url": mailpit_url,
        }, sort_keys=True))
    else:
        ok(f"WordPress: {url}")
        ok(f"Mailpit:   {mailpit_url}")


def _prepare_mu_plugin_directory(instance: str, *, capture: bool = False) -> None:
    """Make the shared mu-plugin directory writable by host and container tools.

    Docker can create a fresh bind-mounted document root as ``www-data``. The
    Sandbox controller writes generated mu-plugins from the host, so grant the
    narrowly scoped directory shared write access before those writes rather
    than depending on image-entrypoint timing or host/container UID parity.
    """
    if _is_herd_instance(instance):
        return
    compose(
        "exec", "-T", "wp", "sh", "-c",
        "mkdir -p /var/www/html/wp-content/mu-plugins && "
        "chown -R www-data:www-data /var/www/html/wp-content/mu-plugins && "
        "chmod -R a+rwX /var/www/html/wp-content/mu-plugins",
        instance=instance, check=True, capture=capture,
    )

def cmd_down(cfg, args) -> None:
    owner = _core().registry_find_instance(args.resolved_instance)
    from sandbox.runtimes.rexenv.composition import is_rexenv_record
    if owner and is_rexenv_record(owner):
        _rexenv_start_stop(owner, args.resolved_instance, "stop")
        ok(f"stopped RexEnv instance '{args.resolved_instance}'")
        return
    if owner and owner.get("kind") == "compose":
        result = runtime_service(cfg).invoke(OperationRequest(owner["root"], "stop", label=owner.get("label", "default")))
        if isinstance(result, OperationError):
            die(result.message)
        ok(f"stopped generic instance '{args.resolved_instance}'")
        stop_proxy_if_idle(cfg)
        return
    if _is_herd_instance(args.resolved_instance):
        info("host-served by Herd — nothing to stop (sites serve while Herd "
             "runs). Remove entirely with: ./sb instance delete "
             f"{args.resolved_instance}")
        return
    if owner and owner.get("root"):
        with _core().project_lock(owner["root"]):
            current = _core().registry_get(
                owner["root"], label=owner.get("label", "default"))
            if not current or current.get("instance") != args.resolved_instance:
                die("instance ownership changed; retry after checking status")
            compose("down", instance=args.resolved_instance)
            # A successful down removes containers. Record that transition so
            # ensure resumes the retained data instead of attesting absent mounts.
            _core().registry_put(owner["root"],
                                 label=owner.get("label", "default"), status="stopped")
    else:
        compose("down", instance=args.resolved_instance)
    # Spec 082: the last local instance going down takes the idle proxy with it.
    stop_proxy_if_idle(cfg)

def cmd_status(cfg, args) -> None:
    include_stats = bool(getattr(args, "stats", False))
    if include_stats and getattr(args, "remote", None) and not getattr(args, "local", False):
        die("status --stats is local-only; use remote service diagnostics --processes for a remote host")
    remote_result = _remote_lifecycle(cfg, args, "status")
    if remote_result is not None:
        remote_exit = _status_exit_code(remote_result)
        if remote_exit or "exit_code" in remote_result:
            remote_result = dict(remote_result)
            remote_result["exit_code"] = remote_exit
            if remote_exit:
                remote_result["ok"] = False
        if getattr(args, "json", False):
            print(json.dumps(_public_status_json(remote_result), sort_keys=True))
        else:
            error = remote_result.get("error")
            if (isinstance(error, Mapping)
                    and error.get("code") == "remote_instance_unavailable"):
                target = remote_result.get("target")
                if not isinstance(target, Mapping):
                    target = {}
                workspace = (target.get("workspace")
                             or getattr(args, "workspace", None) or "default")
                remote_name = target.get("remote") or getattr(args, "remote", None)
                remote_label = f" on {remote_name!r}" if remote_name else ""
                print(
                    f"Remote workspace {workspace!r}{remote_label}: unavailable "
                    "(no registered Sandbox instance)."
                )
                if remote_name:
                    print(
                        "  Inspect registered instances with: ./sb instances "
                        f"--remote {shlex.quote(str(remote_name))} --json"
                    )
            else:
                label = (remote_result.get("label")
                         or getattr(args, "workspace", None) or "default")
                print(f"{label}: "
                      f"{remote_result.get('status', remote_result.get('code', 'unknown'))}")
            if isinstance(remote_result.get("php_extensions"), Mapping):
                public_extensions = _public_status_json(remote_result["php_extensions"])
                if isinstance(public_extensions, Mapping):
                    print(_render_php_extension_text(public_extensions))
        if remote_exit:
            raise SystemExit(remote_exit)
        return
    inst = args.resolved_instance
    if getattr(args, "json", False):
        payload = _status_json_payload(
            cfg, inst, refresh=bool(getattr(args, "refresh", False)),
            include_stats=include_stats)
        print(json.dumps(_public_status_json(payload), sort_keys=True, default=str))
        if _status_exit_code(payload):
            raise SystemExit(_status_exit_code(payload))
        return
    owner = _core().registry_find_instance(inst)
    runtime_data = None
    from sandbox.runtimes.rexenv.composition import is_rexenv_record
    if is_rexenv_record(owner):
        payload = _status_json_payload(cfg, inst, refresh=bool(getattr(args, "refresh", False)))
        error = payload.get("error") if isinstance(payload.get("error"), Mapping) else None
        if error:
            die(str(error.get("message")))
        reason = payload.get("reason") if isinstance(payload.get("reason"), Mapping) else {}
        ok(f"RexEnv instance: {inst} ({payload.get('state')}) at {payload.get('url') or ''}"
           + (f" -- {reason.get('code')}: {reason.get('message')}" if reason else ""))
        if _status_exit_code(payload):
            raise SystemExit(_status_exit_code(payload))
        return
    if owner and owner.get("kind") == "compose":
        result = runtime_service(cfg).invoke(OperationRequest(
            owner["root"], "status", label=owner.get("label", "default"),
            arguments={"refresh": bool(getattr(args, "refresh", False))},
        ))
        if isinstance(result, OperationError):
            die(result.message)
        data = dict(result.data)
        runtime_data = data
        ok(f"Generic Compose instance: {inst} ({data.get('status')}) at {data.get('url', '')}")
        for line in runtime_health_lines(runtime_data):
            (info if line.startswith("Optional runtime gaps:") else ok)(line)
        if include_stats:
            _render_container_stats(inst)
        return
    if owner and owner.get("root"):
        result = runtime_service(cfg).invoke(OperationRequest(
            project_root=owner["root"],
            operation="status",
            label=owner.get("label", "default"),
            arguments={"refresh": bool(getattr(args, "refresh", False))},
        ))
        if isinstance(result, OperationError):
            die(result.message)
        runtime_data = dict(result.data)
    if _is_herd_instance(inst):
        entry = owner or {}
        up = _instance_reachable(entry)
        ok(f"Instance: {inst}  (host-served by Herd — "
           f"{'reachable' if up else 'NOT reachable'} at {entry.get('url')})")
    else:
        compose("ps", instance=inst)
    if include_stats:
        _render_container_stats(inst)
    apf = active_project_file(inst)
    ff = focus_file(inst)
    srv = mcp_server_name(inst)
    ok(f"Instance: {inst}  (Claude tools: mcp__{srv}__*)")
    ok(f"Server: {resolve_instances(cfg)[inst].get('server', 'nginx')}")
    exposure = _port_exposure(
        resolve_instances(cfg)[inst],
        None if _is_herd_instance(inst) else _read_containers(inst), instance=inst)
    if exposure is not None:
        line = _port_exposure_line(exposure)
        (ok if exposure["in_sync"] and exposure["configured"]["scope"] == "loopback"
         else info)(line)
    if owner and owner.get("root"):
        ok(f"Project: {owner['root']}")
    if runtime_data is not None:
        for line in runtime_health_lines(runtime_data):
            (info if line.startswith("Optional runtime gaps:") else ok)(line)
    else:
        info("No project registered (cd into a plugin repo and run ./sb ensure)")
    if ff.exists():
        ok(f"Focused plugin: {ff.read_text().strip()}")
    else:
        info("No focused plugin (run: ./sb focus <slug>)")
    # Keep the wp-admin snapshot bridge reachable for running instances (it only
    # auto-starts on `sb up`, so an already-running instance would otherwise have
    # no bridge — Tools → Sandbox Snapshots would fail to connect).
    if not _is_herd_instance(inst) and _bridge_token_for(inst):
        _ensure_bridge_server()
    extension_data = php_extension_status(resolve_instances(cfg)[inst], instance=inst)
    if extension_data is not None:
        print(_render_php_extension_text(extension_data))
        if _status_exit_code({"php_extensions": extension_data}):
            raise SystemExit(_status_exit_code({"php_extensions": extension_data}))


_STATUS_SENSITIVE_KEY = re.compile(
    r"(?:^sandbox_autologin$|login_url|token|password|passphrase|secret|credential|"
    r"cookie|authorization|api[_-]?key|private[_-]?key|basic[_-]?auth|access[_-]?key)",
    re.IGNORECASE,
)
_STATUS_AUTOLOGIN_VALUE = re.compile(
    r"(?i)(sandbox_autologin=)[^&#\s\"']*",
)


def _public_status_json(value):
    """Copy status data while omitting credential-like fields for JSON output."""
    if isinstance(value, Mapping):
        return {
            _public_status_string(str(key)): _public_status_json(child)
            for key, child in value.items()
            if not _STATUS_SENSITIVE_KEY.search(str(key))
        }
    if isinstance(value, list):
        return [_public_status_json(child) for child in value]
    if isinstance(value, tuple):
        return tuple(_public_status_json(child) for child in value)
    if isinstance(value, str):
        return _public_status_string(value)
    return value


def _public_status_string(value: str) -> str:
    """Apply shared credential detection/redaction without rewriting safe URLs."""
    from sandbox.services.redaction import argv_contains_credentials, redact_text

    value = _STATUS_AUTOLOGIN_VALUE.sub(r"\1[REDACTED]", value)
    return redact_text(value) if argv_contains_credentials([value]) else value


def _status_exit_code(payload: Mapping[str, object]) -> int:
    """Return the emitted status document's stable process result."""
    extension = payload.get("php_extensions")
    failed = payload.get("ok", True) is False or (
        isinstance(extension, Mapping) and extension.get("ok", True) is False)
    values = [payload.get("exit_code")]
    if isinstance(extension, Mapping):
        values.append(extension.get("exit_code"))
    for value in values:
        if isinstance(value, int) and not isinstance(value, bool) and value != 0:
            return max(1, min(value, 255)) if value > 0 else 1
    return 1 if failed else 0


def _render_php_extension_text(report: Mapping[str, object]) -> str:
    """Render the canonical extension report without introducing new data."""
    desired = report.get("desired") if isinstance(report.get("desired"), Mapping) else {}
    catalog = desired.get("catalog") if isinstance(desired.get("catalog"), Mapping) else {}
    readiness = report.get("readiness") if isinstance(report.get("readiness"), Mapping) else {}
    staleness = report.get("staleness") if isinstance(report.get("staleness"), Mapping) else {}
    drift = report.get("drift") if isinstance(report.get("drift"), Mapping) else {}
    lines = ["\nPHP extensions:"]
    lines.append(f"  Profile: {desired.get('profile') or 'none'}")
    lines.append("  Catalog: revision " + str(catalog.get("revision", "unknown"))
                 + " (" + str(catalog.get("digest", "unavailable")) + ")")
    lines.append(f"  Resolution digest: {desired.get('resolution_digest', 'unavailable')}")
    if desired.get("build_digest"):
        lines.append(f"  Build digest: {desired['build_digest']}")
    lines.append("  Readiness: " + str(readiness.get("state", "unknown"))
                 + "; staleness: " + str(staleness.get("state", "unknown"))
                 + "; drift: " + str(drift.get("state", "unknown")))
    observed = report.get("observed") if isinstance(report.get("observed"), Mapping) else {}
    for plane in ("web", "cli", "exec", "phpunit"):
        row = observed.get(plane) if isinstance(observed.get(plane), Mapping) else {}
        detail = str(row.get("state", "unavailable"))
        if row.get("php_version"):
            detail += " (PHP " + str(row["php_version"]) + ")"
        lines.append(f"  {plane}: {detail}")
    issues = report.get("issues") if isinstance(report.get("issues"), list) else []
    for issue in issues:
        if isinstance(issue, Mapping):
            suffix = f" [{issue.get('extension')}]" if issue.get("extension") else ""
            lines.append(f"  ! {issue.get('code', 'plane_drift')}{suffix}: "
                         f"{issue.get('message', '')}")
    return "\n".join(lines)


def _status_json_payload(cfg, inst: str, *, refresh: bool = False,
                         include_stats: bool = False) -> dict:
    """Return one bounded, machine-readable status document.

    The human status path intentionally has progress output and health hints.
    Keep the JSON path independent so Docker's command banner, focus hints,
    and bridge reconciliation can never corrupt a parser's single document.
    """
    owner = _core().registry_find_instance(inst) or {}
    from sandbox.runtimes.rexenv.composition import is_rexenv_record
    if is_rexenv_record(owner):
        # No containers to list: the RexEnv backend observes its own site, by
        # the record, so a changed project still reports what exists.
        from sandbox.application.context import rexenv_backend
        result = rexenv_backend().invoke(OperationRequest(
            owner.get("root", ""), "status", label=owner.get("label", "default"),
            arguments={"refresh": refresh},
        ))
        return {"ok": bool(result.ok), "instance": inst, "kind": "wordpress",
                **dict(result.data)}
    if owner.get("kind") == "compose":
        result = runtime_service(cfg).invoke(OperationRequest(
            owner.get("root", ""), "status", label=owner.get("label", "default"),
            arguments={"refresh": refresh},
        ))
        if isinstance(result, OperationError):
            return {"ok": False, "instance": inst,
                    "error": {"code": result.code, "message": result.message}}
        payload = {"ok": bool(result.ok), "instance": inst, "kind": "compose",
                   **dict(result.data)}
        if include_stats:
            from sandbox.services.container_stats import local_container_stats
            payload["container_resources"] = local_container_stats(inst)
        return payload

    runtime_data = None
    runtime_error = None
    if owner.get("root"):
        try:
            result = runtime_service(cfg).invoke(OperationRequest(
                owner["root"], "status", label=owner.get("label", "default"),
                arguments={"refresh": refresh},
            ))
            if isinstance(result, OperationError):
                runtime_error = {"code": result.code, "message": result.message}
            else:
                runtime_data = dict(result.data)
        except Exception as exc:
            # A stale registry row must remain observable as a typed, partial
            # result. Status is diagnostic and must not turn a missing checkout
            # into a traceback (or prevent an independent resource snapshot).
            runtime_error = {
                "code": "project_observation_unavailable",
                "message": str(exc).replace("\n", " ")[:240],
            }

    instance_cfg = (resolve_instances(cfg).get(inst) or {})
    containers = []
    containers_read = False
    if not _is_herd_instance(inst) and instance_cfg:
        ps = compose("ps", "--format", "json", instance=inst,
                     check=False, capture=True)
        containers_read = getattr(ps, "returncode", 1) == 0
        for line in (getattr(ps, "stdout", "") or "").splitlines():
            try:
                containers.append(json.loads(line))
            except (TypeError, ValueError):
                continue
    reachable = _instance_reachable(owner) if owner else False
    fallback_url = site_url(instance_cfg) if instance_cfg else None
    payload = {
        "ok": bool(runtime_data is not None or reachable),
        "instance": inst,
        "kind": "wordpress",
        "label": owner.get("label", "default"),
        "root": owner.get("root"),
        "url": owner.get("url") or instance_cfg.get("url") or fallback_url,
        "server": instance_cfg.get("server", owner.get("server", "nginx")),
        "reachable": reachable,
        "containers": containers,
    }
    exposure = _port_exposure(instance_cfg, containers if containers_read else None,
                              instance=inst)
    if exposure is not None:
        payload["port_exposure"] = exposure
    if runtime_data is not None:
        payload["runtime"] = runtime_data
    if runtime_error is not None:
        payload["error"] = runtime_error
    if include_stats and not _is_herd_instance(inst):
        from sandbox.services.container_stats import local_container_stats
        payload["container_resources"] = local_container_stats(inst)
    extension_data = php_extension_status(instance_cfg, instance=inst)
    if extension_data is not None:
        payload["php_extensions"] = extension_data
        payload["ok"] = bool(payload["ok"] and extension_data.get("ok"))
        payload["exit_code"] = 0 if payload["ok"] else 1
    return payload


_WILDCARD_ADDRESSES = frozenset({"", "0.0.0.0", "::", "[::]", "*"})


def _read_containers(inst: str) -> list | None:
    """Running containers of the instance (`compose ps --format json`), or
    None when they could not be read."""
    try:
        ps = compose("ps", "--format", "json", instance=inst, check=False, capture=True)
    except (OSError, subprocess.SubprocessError):
        return None
    stdout = getattr(ps, "stdout", None)
    if getattr(ps, "returncode", 1) != 0 or not isinstance(stdout, str):
        return None
    rows: list = []
    for line in stdout.splitlines():
        try:
            rows.append(json.loads(line))
        except (TypeError, ValueError):
            continue
    return rows


def _published_ports(containers) -> list[dict] | None:
    """Every host-published port of the running containers, or None when there
    is nothing to read (no rows: stopped, or not readable)."""
    if not containers:
        return None
    rows = []
    for item in containers:
        rows.extend(item if isinstance(item, list) else [item])
    ports = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        for publisher in row.get("Publishers") or []:
            if not isinstance(publisher, Mapping):
                continue
            published = publisher.get("PublishedPort")
            if not isinstance(published, int) or published <= 0:
                continue
            ports.append({"service": str(row.get("Service") or ""),
                          "host_ip": str(publisher.get("URL") or ""),
                          "host_port": published,
                          "container_port": publisher.get("TargetPort")})
    return ports or None


def _port_exposure(instance_cfg: Mapping, containers=None, *,
                   instance: str) -> dict | None:
    """What the config asks for and what the running containers publish.

    ``configured.scope`` is ``network`` only with the ``exposeToNetwork``
    opt-in, else ``loopback``. ``published.scope`` comes from the containers'
    own publishers: ``loopback`` (every port on a configured local address),
    ``network`` (every port on every interface or another address),
    ``mixed``, or ``unknown`` when no running container could be read.
    Containers created before the loopback default, or before the opt-in
    changed, keep their old binding until they are recreated; ``in_sync`` is
    then false and ``next_command`` recreates web, database and Mailpit.
    Herd serves through the host and publishes nothing, so it has no entry."""
    if not instance_cfg or instance_cfg.get("server") == "herd":
        return None
    exposed = instance_exposed_to_network(instance_cfg)
    local_hosts = [] if exposed else publish_hosts(instance_cfg)
    configured = {"scope": "network" if exposed else "loopback",
                  "hosts": ["*"] if exposed else list(local_hosts)}
    ports = _published_ports(containers)
    if ports is None:
        published = {"scope": "unknown", "ports": []}
        in_sync = None
    else:
        local = {"127.0.0.1", "::1", *local_hosts}
        kinds = set()
        for port in ports:
            address = port["host_ip"]
            if address in _WILDCARD_ADDRESSES:
                port["scope"] = "network"
            elif address in local or address.startswith("127."):
                port["scope"] = "loopback"
            else:
                port["scope"] = "network"
            kinds.add(port["scope"])
        scope = kinds.pop() if len(kinds) == 1 else "mixed"
        published = {"scope": scope, "ports": ports}
        if exposed:
            in_sync = all(port["host_ip"] in _WILDCARD_ADDRESSES for port in ports)
        else:
            in_sync = scope == "loopback"
    return {
        "configured": configured,
        "published": published,
        "expose_to_network": exposed,
        "in_sync": in_sync,
        "next_command": None if in_sync is not False else f"./sb up --instance {instance}",
    }


def _port_exposure_line(exposure: Mapping) -> str:
    """One plain status line for ``_port_exposure``."""
    configured = exposure["configured"]
    published = exposure["published"]
    wanted = ("every network interface (exposeToNetwork: true)"
              if configured["scope"] == "network"
              else f"local only ({', '.join(configured['hosts'])})")
    if exposure["in_sync"] is None:
        return (f"Ports: not known (no running containers could be read); "
                f"configured: {wanted}")
    if exposure["in_sync"]:
        if configured["scope"] == "network":
            return ("Ports: published on every network interface (exposeToNetwork: true); "
                    "other machines on the network can reach this site, its database and Mailpit")
        return f"Ports: local only ({', '.join(configured['hosts'])})"
    if configured["scope"] == "loopback":
        wide = [f"{port['service']} {port['host_port']}" for port in published["ports"]
                if port["scope"] == "network"]
        found = f"still publish {', '.join(wide)} on every network interface"
    else:
        narrow = [f"{port['service']} {port['host_port']} ({port['host_ip']})"
                  for port in published["ports"] if port["host_ip"] not in _WILDCARD_ADDRESSES]
        found = f"still publish {', '.join(narrow)} on that address only"
    return (f"Ports: configured {wanted}, but the running containers {found}. "
            f"Run {exposure['next_command']} to recreate the web server, database and "
            "Mailpit with the configured binding (data is kept).")


def _render_container_stats(instance: str) -> None:
    from sandbox.services.container_stats import local_container_stats

    snapshot = local_container_stats(instance)
    if snapshot["status"] == "unavailable":
        code = (snapshot.get("error") or {}).get("code", "unavailable")
        info(f"Container resources: unavailable ({code})")
        return
    print("\nContainer resources (point-in-time):")
    if not snapshot["rows"]:
        print("  no running containers")
        return
    for row in snapshot["rows"]:
        print(f"  {row['name']}: CPU {row['cpu_percent']:.2f}%  "
              f"memory {row['memory_used_bytes']} bytes ({row['memory_percent']:.2f}%)  "
              f"PIDs {row['pids']}")

def cmd_logs(cfg, args) -> None:
    remote_result = _remote_lifecycle(cfg, args, "logs")
    if remote_result is not None:
        if remote_result.get("output"):
            print(remote_result["output"], end="")
        return
    owner = _core().registry_find_instance(args.resolved_instance)
    if owner and owner.get("kind") == "compose":
        result = runtime_service(cfg).invoke(OperationRequest(owner["root"], "logs", label=owner.get("label", "default")))
        if isinstance(result, OperationError):
            die(result.message)
        print(result.data.get("output", ""), end="")
        return
    if _is_herd_instance(args.resolved_instance):
        die("no containers on a herd instance — tail the WP debug log instead: "
            f"tail -f runtime/wp-{args.resolved_instance}/wp-content/debug.log")
    from sandbox.runtimes.rexenv.dispatch import is_rexenv_instance, rexenv_read_logs
    if is_rexenv_instance(args.resolved_instance):
        lines = _log_tail(args)
        try:
            log_result = rexenv_read_logs(args.resolved_instance, source="nginx", lines=lines)
        except (OSError, RuntimeError) as exc:
            die(str(exc))
        content = log_result.get("content", "")
        if content:
            print(content, end="" if content.endswith("\n") else "\n")
        return
    lines = _log_tail(args)
    options = ["--no-color", f"--tail={lines}"]
    if getattr(args, "since", None):
        options.append(f"--since={args.since}")
    if getattr(args, "follow", False):
        options.append("-f")
    compose("logs", *options, "wp", "db", instance=args.resolved_instance)


def _log_tail(args) -> int:
    """Validate the bounded log snapshot requested by local/remote callers."""
    lines = getattr(args, "lines", 200)
    if isinstance(lines, bool) or not isinstance(lines, int) or not 1 <= lines <= 1000:
        die("log lines must be between 1 and 1000", 2)
    since = getattr(args, "since", None)
    if since is not None and (not isinstance(since, str) or len(since) > 64):
        die("log since must be an RFC 3339 timestamp or Unix seconds (max 64 characters)", 2)
    return lines


def _direct_remote_lifecycle(remote_name: str, instance: str,
                             args, action: str) -> dict:
    """Observe one known remote instance without a local project workspace."""
    from sandbox.core import _remote

    remote = _remote.get_remote(remote_name)
    if not isinstance(remote, dict):
        die(
            f"unknown remote {remote_name!r}; run `./sb remote list` "
            "or select another explicit target"
        )
    if not remote.get("provisioned"):
        die(f"remote {remote_name!r} is not provisioned")
    capabilities = remote.get("capabilities")
    if not isinstance(capabilities, (list, tuple, set)) \
            or "job.exec" not in capabilities:
        die(f"remote {remote_name!r} does not advertise 'job.exec'")

    command = [
        _remote.remote_sb_path(remote), action, "--local",
        "--instance", str(instance),
    ]
    if action == "logs":
        command.extend(["--lines", str(_log_tail(args))])
        if getattr(args, "since", None):
            command.extend(["--since", args.since])
        if getattr(args, "follow", False):
            command.append("--follow")
    if action == "status":
        command.append("--json")
        if getattr(args, "refresh", False):
            command.append("--refresh")
    result = _remote.ssh_run(
        remote, __import__("shlex").join(command), timeout=25,
    )
    target = {"remote": remote_name, "instance": str(instance)}
    if action == "logs":
        if result.returncode != 0:
            die((result.stderr or result.stdout or f"remote {action} failed").strip()[:2000])
        return {"ok": True, "action": action, "output": result.stdout or "",
                "target": target}

    try:
        payload = json.loads((result.stdout or "").strip())
    except (TypeError, ValueError):
        payload = None
    if not isinstance(payload, Mapping) and result.returncode != 0:
        unavailable = _remote_instance_unavailable(
            result.stderr or result.stdout or "",
            target=target,
        )
        if unavailable is not None:
            return unavailable
        die((result.stderr or result.stdout or f"remote {action} failed").strip()[:2000])
    if isinstance(payload, Mapping) and result.returncode != 0:
        payload = dict(payload)
        payload["ok"] = False
        payload["exit_code"] = result.returncode
    return {**(payload or {"ok": True}), "target": target}


def _remote_readiness_doctor_rows(project_root: str) -> list[tuple[str, bool, str]]:
    """Readiness rows for the remote the project declares, registered or not
    (spec 063 FR-019). Only ``not_ready`` fails; the other states are notes."""
    from sandbox.application.context import durable_job_dependencies
    from sandbox.readiness import check as _readiness
    try:
        declared = durable_job_dependencies()["target_service"].declared_remote(project_root)
    except Exception:
        return []
    if not declared:
        return []
    probes = _readiness.default_probes()
    proof = None
    try:
        target = probes.resolve(project_root, declared)
        proof = _readiness.reusable(
            declared, (getattr(target, "sources", None) or {}).get("identity") or target.project_root,
            probes=probes)
    except Exception:
        pass
    proof = proof or _readiness.run(project_root, declared, probes=probes)
    found = []
    for item in proof.get("rows") or []:
        detail = item.get("reason") or item.get("probe_state")
        label = f"{declared} (declared): {item['aspect']} {item['state']}"
        if detail:
            label += f" ({detail})"
        found.append((label, item["state"] != "not_ready", item.get("remedy") or ""))
    return found


def _ensure_refusal(exc, remote_name: str | None) -> dict:
    """``ensure --remote``'s error object carrying the readiness refusal."""
    return {"ok": False, "status": "blocked", "code": exc.code,
            "error": {"code": exc.code, "message": str(exc)},
            "detail": exc.detail, "remedy": exc.detail.get("remedy"),
            "side_effects": {"staging_started": False, "bytes_transferred": 0},
            "target": {"remote": remote_name}}


def _remote_lifecycle(cfg, args, action: str) -> dict | None:
    """Run instance lifecycle operations against a selected provisioned remote."""
    remote_name = getattr(args, "remote", None)
    from sandbox.application.context import durable_job_dependencies
    from sandbox.application.target_service import TargetResolutionError
    from sandbox.jobs.models import TargetRequest
    from sandbox.core import _remote
    direct_instance = getattr(args, "instance", None)
    if (
        action in {"status", "logs"}
        and remote_name
        and direct_instance
        and not getattr(args, "project_dir", None)
    ):
        return _direct_remote_lifecycle(remote_name, direct_instance, args, action)
    project_dir = getattr(args, "project_dir", None) or os.getcwd()
    workspace = getattr(args, "workspace", None) or getattr(args, "label", None)
    try:
        target = durable_job_dependencies()["target_service"].resolve(TargetRequest(
            project_dir=project_dir, local=bool(getattr(args, "local", False)), remote=remote_name,
            config_file=getattr(args, "config_file", None),
            workspace=workspace, required_capability="job.exec",
            # Instance lifecycle never infers a remote: `sb ensure`/`status`/
            # `logs` with no selector boot and inspect the LOCAL instance, as
            # they did before target inference existed. A remote is used only
            # for --remote NAME or a project whose runtime default is remote.
            allow_inferred_remote=False))
    except TargetResolutionError as exc:
        # Legacy compatibility tests and callers may invoke ensure from a
        # non-project directory without a target selector. Preserve the
        # existing runtime preflight path in that case; explicit remote
        # selection and configured remote errors still fail closed.
        if exc.code == "invalid_project" and not remote_name and not getattr(args, "local", False):
            return None
        if action == "ensure":
            from sandbox.readiness.errors import registration_refusal
            refusal = registration_refusal(exc)
            if refusal is not None:
                return _ensure_refusal(refusal, refusal.remote)
        die(f"{exc.code}: {exc}")
    if not _target_is_remote(target):
        return None
    remote = target.remote or _remote.get_remote(target.remote_name)
    if action == "ensure":
        from sandbox.readiness.gate import require_ready
        from sandbox.readiness.errors import RemoteNotReadyError
        try:
            # Readiness first, so an unreachable remote refuses with the same
            # remote_not_ready_reachability contract as every other path.
            readiness_proof = require_ready(target.project_root, target.remote_name,
                                            target=target)
        except RemoteNotReadyError as exc:
            # Refused before any source byte leaves this machine.
            return _ensure_refusal(exc, target.remote_name)
        # A reachability probe that timed out is `unknown` and does not refuse;
        # the existing guard still answers that case.
        refusal = _remote_ensure_reachability(target.remote_name, remote)
        if refusal is not None:
            return refusal
        deployed = _remote.deploy_exact_working_tree(
            remote, target.project_root, remote_name=target.remote_name,
        )
        target_path = _remote.prepare_remote_workspace(
            remote, target.project_root, target.workspace_label,
            deployed_path=deployed["target_path"])
    else:
        deployed = None
        target_path = _remote.remote_workspace_path(
            remote, target.project_root, target.workspace_label)
    sb = _remote.remote_sb_path(remote)
    # The durable workspace label belongs to the outer remote controller.  It
    # selects the staged checkout above; it is not an inner instance label for
    # the co-located CLI.  Let that CLI resolve its registered default (or
    # report a genuine ambiguity) from the staged project root.  `ensure` is
    # intentionally different: it creates the requested reusable inner label,
    # so retain its explicit `--label` + `--create` contract.
    command = [sb, action, "--local", "--project-dir", target_path]
    if getattr(args, "config_file", None):
        from sandbox.config.descriptors import explicit_primary_config
        selected = explicit_primary_config(target.project_root, args.config_file)
        command.extend([
            "--config-file", str(selected.relative_to(Path(target.project_root))),
        ])
    if action == "logs":
        command.extend(["--lines", str(_log_tail(args))])
        if getattr(args, "since", None):
            command.extend(["--since", args.since])
        if getattr(args, "follow", False):
            command.append("--follow")
    if action == "ensure":
        command.extend(["--label", target.workspace_label, "--create"])
    # `ensure` must report the instance record (url, ports, instance name) the
    # same way the local path does; without --json the remote prints human text,
    # `_last_json` finds nothing, and callers get a bare {"ok": true} with no URL.
    if action in ("status", "ensure"):
        command.append("--json")
    reveal_login = action == "ensure" and bool(getattr(args, "reveal_login", False))
    if reveal_login:
        # The remote redacts its own JSON, so the token has to be asked for on
        # the VPS side too; asking here alone would only reveal a placeholder.
        command.append("--reveal-login")
    shlex_join = __import__("shlex").join
    if action == "ensure":
        result = _remote.ssh_run_bounded(
            remote, shlex_join(command), timeout=900,
            max_output=_REMOTE_ENSURE_JSON_MAX_BYTES,
            terminate_on_output_limit=True,
        )
    else:
        result = _remote.ssh_run(remote, shlex_join(command), timeout=25)
    if reveal_login and result.returncode != 0 \
            and "--reveal-login" in (result.stderr or "") \
            and "unrecognized arguments" in (result.stderr or ""):
        # A remote staged from an older runtime has no such flag. Losing the
        # token is worth far less than losing the instance, so boot it anyway
        # and let the record carry the redacted placeholder; `sb remote
        # provision` restages the runtime when the token is actually needed.
        info(f"remote '{target.remote_name}' runtime predates --reveal-login; "
             "ensuring without it (run `./sb remote provision` to restage)")
        command.remove("--reveal-login")
        reveal_login = False
        result = _remote.ssh_run_bounded(
            remote, shlex_join(command), timeout=900,
            max_output=_REMOTE_ENSURE_JSON_MAX_BYTES,
            terminate_on_output_limit=True,
        )
    payload = None
    if action == "status":
        try:
            payload = json.loads((result.stdout or "").strip())
        except (TypeError, ValueError):
            payload = None
        if not isinstance(payload, Mapping) and result.returncode != 0:
            unavailable = _remote_instance_unavailable(
                result.stderr or result.stdout or "",
                target={"remote": target.remote_name, "workspace": target.workspace_label},
            )
            if unavailable is not None:
                return unavailable
            die((result.stderr or result.stdout or f"remote {action} failed").strip()[:2000])
        if isinstance(payload, Mapping) and result.returncode != 0:
            payload = dict(payload)
            payload["ok"] = False
            payload["exit_code"] = result.returncode
    elif action == "ensure" and result.returncode != 0:
        payload = _remote_ensure_failure(result)
    elif result.returncode != 0:
        die((result.stderr or result.stdout or f"remote {action} failed").strip()[:2000])
    elif action != "logs":
        if action == "ensure":
            payload, parse_code = _remote_ensure_document(result.stdout or "")
        else:
            payload, parse_code = _remote._last_json(result.stdout or ""), ""
        if payload is None:
            messages = {
                "remote_output_too_large": (
                    f"remote {action} JSON output exceeded "
                    f"{_REMOTE_ENSURE_JSON_MAX_BYTES} bytes"
                ),
                "remote_invalid_output": f"remote {action} returned invalid JSON output",
            }
            payload = {
                "ok": False,
                "error": {
                    "code": parse_code or "remote_empty_output",
                    "message": messages.get(
                        parse_code, f"remote {action} returned no JSON output"
                    ),
                },
            }
        if reveal_login and isinstance(payload, dict):
            # Lift ONE field out of the unredacted remote document: the
            # autologin URL the operator explicitly asked for. Everything else
            # stays as the redacted parse produced it.
            raw, _parse_code = _remote_ensure_document(
                result.stdout or "", redact=False
            )
            raw = raw or {}
            revealed = raw.get("login_url")
            if isinstance(revealed, str) and "sandbox_autologin=" in revealed:
                payload["login_url"] = revealed
    if action == "logs":
        return {"ok": True, "action": action, "output": result.stdout or "",
                "target": {"remote": target.remote_name, "workspace": target.workspace_label}}
    result_payload = {**(payload or {"ok": True}), "target": {"remote": target.remote_name,
                      "workspace": target.workspace_label}, "source": deployed}
    if action == "ensure" and result_payload.get("ok") is not False:
        from sandbox.readiness import check as _readiness
        try:
            _readiness.record_ensure(
                target.remote_name, (getattr(target, "sources", None) or {}).get("identity") or target.project_root,
                proof=readiness_proof)
        except (OSError, ValueError):
            pass  # the handoff row stays unknown; the ensure itself succeeded
    return result_payload

def cmd_shell(cfg, args) -> None:
    error = preflight_instance_capability(cfg, args.resolved_instance, "wordpress.exec")
    if error is not None:
        die(error.message)
    from sandbox.application.context import managed_native_instance_selected
    if managed_native_instance_selected(args.resolved_instance) is not None:
        die("managed-native interactive shell requires an adapter-owned terminal; "
            "Compose/host fallback is disabled")
    if _is_herd_instance(args.resolved_instance):
        die("no containers on a herd instance — the WP install is on the host "
            f"at runtime/wp-{args.resolved_instance}/")
    compose("exec", "wp", "bash", instance=args.resolved_instance)


def _download_wordpress_core(instance: str, args: list[str], server: str) -> None:
    """Install core as the same unprivileged user used by the web tier.

    The official Apache/FPM images seed a bind-mounted document root before
    Sandbox replaces that tree. OpenLiteSpeed does not ship WordPress core, so
    waiting for the same seed there can never complete. Reconcile each Docker
    runtime's actual docroot and uid before downloading; otherwise tar emits one
    permission error per core file and a remote bootstrap can appear to hang
    while its output pipe fills.
    """
    if server != "herd":
        runtime = _server_runtime(server)
        docroot = runtime["docroot"]
        if server in ("apache", "nginx"):
            deadline = time.monotonic() + 30
            while True:
                seeded = compose(
                    "exec", "-T", "wp", "sh", "-c",
                    f"test -f {docroot}/wp-includes/version.php && "
                    f"{{ test -f {docroot}/wp-includes/Requests/src/Requests.php "
                    f"|| test -f {docroot}/wp-includes/Requests/Requests.php "
                    f"|| {{ test -f {docroot}/wp-includes/class-requests.php "
                    f"&& grep -Eq \"^[$]wp_version = '([0-5]\\.[^']+|6\\.[01]([.-][^']*)?)';\" {docroot}/wp-includes/version.php; }}; }}",
                    instance=instance, check=False, capture=True, timeout=5,
                )
                if getattr(seeded, "returncode", 1) == 0:
                    break
                if time.monotonic() >= deadline:
                    raise RuntimeError(
                        "WordPress image bootstrap did not finish within 30s; "
                        "the document root is still incomplete"
                    )
                time.sleep(0.25)
        compose(
            "exec", "-T", "wp", "chown", "-R", runtime["uid"], docroot,
            instance=instance, check=True,
        )
    # `wp core download` operates on archive files and does not bootstrap the
    # currently mounted WordPress tree, which may be incomplete on first boot.
    wpcli(args, instance=instance, check=True)


def cmd_install(cfg, args) -> None:
    error = preflight_instance_capability(cfg, args.resolved_instance, "wordpress.cli")
    if error is not None:
        die(error.message)
    inst = args.resolved_instance
    inst_cfg = resolve_instances(cfg)[inst]
    adm = inst_cfg["admin"]
    port = inst_cfg["wordpress_port"]
    server = inst_cfg.get("server", "nginx")

    # WordPress bootstrap, made robust for EVERY server:
    #  - The image is PHP-only (wordpress:php8.1) — WP core is downloaded here,
    #    following @wordpress/env's approach. This avoids 'manifest unknown'
    #    errors from non-existent patch-level image tags (e.g. 6.9.4-php8.1).
    #  - When a wp_version is pinned, always force-download it so the container
    #    runs the exact requested version, not whatever ships in the base image.
    #  - A fresh bind mount can contain a partial image-seeded core. Download
    #    before invoking any command that bootstraps WordPress, rather than
    #    probing that partial tree with `core version` or `check-update`.
    wp_v = inst_cfg.get("wp_version")
    if wp_v:
        info(f"downloading WordPress {wp_v}…")
        _download_wordpress_core(
            inst, ["core", "download", "--force", f"--version={wp_v}"], server
        )
    else:
        info("downloading WordPress core (latest)…")
        # Avoid WP-CLI's version-check API for the unpinned path.  The direct
        # official archive is stable, supports the same en_US tarball, and
        # lets WP-CLI verify the downloaded archive without a second
        # version-check request that commonly times out on disposable hosts.
        _download_wordpress_core(
            inst, list(WORDPRESS_LATEST_DOWNLOAD_ARGS),
            server,
        )
    chk = wpcli(["config", "path"], instance=inst, check=False, capture=True)
    if chk.returncode != 0:
        info("generating wp-config.php…")
        if server == "herd":
            # Host MySQL (DBngin) with a per-instance database — every herd
            # instance shares the one host server, unlike docker's per-stack DB.
            wpcli([
                "config", "create",
                f"--dbhost={HERD_DB_HOST}:{HERD_DB_PORT}",
                f"--dbname={_herd_db_name(inst)}",
                f"--dbuser={HERD_DB_USER}", f"--dbpass={HERD_DB_PASSWORD}",
                "--skip-check", "--force",
            ], instance=inst, check=False)
        else:
            wpcli([
                "config", "create",
                "--dbhost=db:3306", "--dbname=wp",
                "--dbuser=wp", "--dbpass=wp",
                "--skip-check", "--force",
            ], instance=inst, check=False)
    if server == "herd":
        # Idempotent: errors when the DB already exists, which is fine.
        wpcli(["db", "create"], instance=inst, check=False, capture=True)
    else:
        _ensure_declared_database(inst)
        _drop_stale_multisite_marker(inst)

    wpcli([
        "core", "install",
        f"--url={site_url(inst_cfg)}",
        f"--title={adm.get('site_title', 'Sandbox')}",
        f"--admin_user={adm.get('user', 'admin')}",
        f"--admin_password={adm.get('password', 'admin')}",
        f"--admin_email={adm.get('email', 'admin@example.com')}",
        "--skip-email",
    ], instance=inst)
    wpcli(["rewrite", "structure", "/%postname%/"], instance=inst)

    # Every sandbox instance is a disposable dev/staging site — several are
    # publicly resolvable once exposed (`sb preview create`, `sb deploy
    # --expose`), and a preview URL usually carries an autologin token. Search
    # engines must never index one. blog_public=0 makes WordPress serve a
    # `Disallow: /` robots.txt AND emit `noindex,nofollow` on every page; the
    # meta tag is the part that matters, since a robots.txt disallow alone still
    # permits URL-only indexing from inbound links. Caddy denies /robots.txt at
    # the exposed edge too (`_remote._caddy_proxy_command`) — this is the
    # in-application half of the same guarantee.
    wpcli(["option", "update", "blog_public", "0"], instance=inst, check=False)

    # Core download repairs the document root as www-data, which also resets
    # the bind-mounted mu-plugin directory. Reapply its narrowly scoped shared
    # write mode before generating the autologin, snapshot, and mail plugins.
    _prepare_mu_plugin_directory(inst)
    _write_host_runtime_muplugins(inst)

    # The OpenLiteSpeed image's vhost template does `autoLoadHtaccess`, but
    # WordPress only writes a physical .htaccess under Apache — under OLS it
    # writes none, so pretty permalinks + /wp-json/ 404. Drop the canonical
    # WP rewrite .htaccess into the docroot so OLS's autoload picks it up.
    if server == "litespeed":
        _ensure_litespeed_htaccess(inst)
    if server in ("litespeed", "herd"):
        # No WORDPRESS_CONFIG_EXTRA env on these runtimes — lsphp can't read
        # the container env, and herd has no container at all. Pin the
        # project's wp-config constants as literals (the host/OLS wp-config
        # is stable: nothing regenerates it, so literals persist).
        _pin_wp_constants_in_config(inst, inst_cfg)

    # Multisite (sandbox.config.json `multisite`): convert the fresh install,
    # write the marker that activates the network constants, and lay down the
    # network rewrite rules. Must run before plugin/theme wiring so those
    # activate against the converted site.
    _convert_multisite(inst, inst_cfg)

    # Auto-provision an Application Password for the MCP server so wp_rest
    # works out of the box. Idempotent: deletes any prior 'wp-mcp' password
    # and re-creates so the value lands in sandbox.local.yml.
    info("Provisioning Application Password for wp-mcp…")
    wpcli([
        "user", "application-password", "delete",
        adm.get("user", "admin"), "wp-mcp", "--all",
    ], instance=inst, check=False, capture=True)
    res = wpcli([
        "user", "application-password", "create",
        adm.get("user", "admin"), "wp-mcp", "--porcelain",
    ], instance=inst, check=False, capture=True)
    app_pw = (res.stdout or "").strip().splitlines()[-1] if res.returncode == 0 else ""
    if app_pw:
        save_local_app_password(app_pw, instance=inst)
        ok("Application Password saved to sandbox.local.yml")
    else:
        info("(Could not auto-create Application Password — set it manually "
             f"in sandbox.local.yml under instances.{inst}.app_password)")

    # The OpenLiteSpeed image pre-installs the LiteSpeed Cache plugin (LSCWP)
    # and enables server-level caching. Disable the plugin so another cache
    # plugin can be tested in isolation.
    if server == "litespeed":
        info("litespeed: deactivating the bundled LiteSpeed Cache plugin")
        wpcli(["plugin", "deactivate", "litespeed-cache"],
              instance=inst, check=False, capture=True)

    # One-click autologin URL — token embedded in the mu-plugin file so it
    # survives a recreated wp-config.php (recreate / fresh install). The WP
    # Docker entrypoint only creates wp-config.php when it is missing.
    import secrets as _secrets
    autologin_token = _secrets.token_hex(16)
    mu_dir = wp_dir(inst) / "wp-content" / "mu-plugins"
    mu_dir.mkdir(parents=True, exist_ok=True)
    (mu_dir / "00-sandbox-autologin.php").write_text(_autologin_mu_plugin(autologin_token))
    save_local_autologin_token(autologin_token, instance=inst)

    # Dashboard snapshots mu-plugin (Tools → Sandbox Snapshots) — calls the host
    # `sb web` bridge. Docker only; snapshots aren't supported on herd yet.
    if server != "herd":
        bridge_token = _secrets.token_hex(16)
        _write_snapshot_muplugin(inst, bridge_token)
        save_local_bridge_token(bridge_token, instance=inst)

    # Capture all PHP mail in the Mailpit container (the image has no working
    # sendmail; without this wp_mail() silently fails). Visible to web + wpcli
    # tiers via the shared bind-mount. NOT on herd — there is no `mailpit`
    # host there, and the mu-plugin would break host mail instead.
    if server != "herd":
        _write_mail_muplugin(inst)
        _write_loopback_muplugin(inst)
        # Cache plugin/theme zip downloads (Templately FSI etc.) — the cache dir
        # is only mounted on docker tiers, so the mu-plugin no-ops on herd anyway.
        _write_dl_cache_muplugin(inst)
        _write_ondemand_muplugin(inst)   # spec 010 — on-demand local plugin sourcing
        _write_licensing_muplugin(inst)  # spec 013 — cross-instance Pro license activation
        _remove_obsolete_builder_authoring_assets(inst)
    elif wp_dir(inst).exists():
        _remove_obsolete_builder_authoring_assets(inst)

    base = site_url(inst_cfg)  # https://<name>.<tld> when secured, else localhost:<port>
    # Install also runs inside ensure and durable jobs. Credentials belong only
    # in the explicitly authorized final ensure result, never progress output.
    ok(f"Admin: {base}/wp-admin")


def wp_is_installed(instance: str) -> bool:
    """Return whether WordPress has completed its database install.

    ``core version`` only proves that files exist; the base image can contain
    those files before the database is initialized.  ``core is-installed`` is
    the idempotency gate needed by ``sb setup``.
    """
    result = wpcli(["core", "is-installed"], instance=instance,
                   check=False, capture=True)
    return result.returncode == 0


def _probe_mcp_server() -> tuple[bool, str]:
    """Check the MCP server import boundary without starting a server."""
    python = MCP_VENV / "bin" / "python"
    if not python.exists():
        return False, "MCP venv is missing"
    probe = (
        "import server; "
        "from app import _require_project_capability; "
        "_require_project_capability('/tmp/sandbox-doctor-probe', None, 'wordpress.cli')"
    )
    try:
        result = subprocess.run(
            [str(python), "-c", probe], cwd=str(MCP_DIR),
            capture_output=True, text=True, timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, str(exc)
    if result.returncode != 0:
        return False, (result.stderr or result.stdout or "import failed").strip()[:500]
    return True, ""


def _project_declares_plugin_check(project_root: str | Path) -> bool:
    """Return whether the resolved project config opts into Plugin Check."""
    try:
        project = _core().load_project_config(str(project_root))
    except Exception:
        return False
    plugins = project.get("plugins_resolved") or project.get("plugins") or {}
    return isinstance(plugins, dict) and "plugin-check" in plugins


def _storage_pressure_doctor_checks() -> list[tuple[str, bool, str]]:
    """Read normalized offline storage-pressure evidence for ``sb doctor``.

    The storage monitor owns record/configuration parsing and deliberately does
    no network, subprocess, or host-probe work for this surface.  This adapter
    keeps the lifecycle command fail-closed if that evidence is unavailable or
    violates the small public ``{label, ok, hint}`` contract.
    """
    try:
        from sandbox.resources.monitor import storage_doctor_checks
        rows = storage_doctor_checks()
    except Exception:
        return [(
            "storage monitor evidence available",
            False,
            "storage monitor evidence could not be read; refresh it with sb resources monitor --json",
        )]

    if not isinstance(rows, list) or not rows:
        return [(
            "storage monitor evidence available",
            False,
            "storage monitor evidence is invalid; refresh it with sb resources monitor --json",
        )]

    checks: list[tuple[str, bool, str]] = []
    for row in rows:
        if not isinstance(row, Mapping) or not isinstance(row.get("label"), str) \
                or not isinstance(row.get("ok"), bool) \
                or not isinstance(row.get("hint"), str):
            return [(
                "storage monitor evidence available",
                False,
                "storage monitor evidence is invalid; refresh it with sb resources monitor --json",
            )]
        checks.append((row["label"], row["ok"], row["hint"]))
    return checks


def _local_runtime_or_die(json_mode: bool, inst):
    """The machine local-runtime selection; an invalid switch fails doctor."""
    from sandbox.config.local_runtime import LocalRuntimeConfigError
    try:
        return local_runtime_selection()
    except LocalRuntimeConfigError as exc:
        if json_mode:
            payload = {"ok": False, "exit_code": 1, "instance": inst,
                       "checks": [{"section": "Local runtime", "label": str(exc),
                                   "ok": False}]}
            print(json.dumps(_public_status_json(payload), sort_keys=True))
            raise SystemExit(1)
        die(str(exc))


def _doctor_remote_only(selection, *, json_mode: bool, report_only: bool,
                        inst) -> None:
    """Doctor for a remote-only controller (spec 082).

    No local container engine is expected, so none is probed and a missing one
    is not a problem. What remains is what this controller does: reach its
    remotes, and its own offline storage record.
    """
    from sandbox.core._remote import list_remotes, remote_doctor_checks
    checks: list[dict] = []
    problems = 0
    current = "Local runtime"

    def section(label: str) -> None:
        nonlocal current
        current = label
        if not json_mode:
            print(f"\n{label}:")

    def check(label: str, ok_: bool, hint: str = "") -> None:
        nonlocal problems
        row = {"section": current, "label": label, "ok": bool(ok_)}
        if not ok_ and hint:
            row["hint"] = hint
        checks.append(row)
        if not ok_:
            problems += 1
        if not json_mode:
            line = f"  {'✓' if ok_ else '✗'} {label}"
            if not ok_ and hint:
                line += f"\n      → {hint}"
            print(line)

    section("Local runtime")
    check("local runtime: none (remote-only; local Docker checks skipped)", True)
    remotes = list_remotes()
    section("Remote targets")
    if not remotes and not json_mode:
        info("  (none configured — add one with `./sb remote add`)")
    for name, remote in sorted(remotes.items()):
        for remote_check in remote_doctor_checks(remote):
            check(f"{name}: {remote_check['label']}", remote_check["ok"],
                  hint=remote_check["hint"])
    section("Storage pressure")
    for label, pressure_ok, pressure_hint in _storage_pressure_doctor_checks():
        check(label, pressure_ok, hint=pressure_hint)
    if json_mode:
        payload = {"ok": problems == 0, "exit_code": 0 if problems == 0 else 1,
                   "instance": inst, "checks": checks,
                   "local_runtime": selection.to_dict()}
        print(json.dumps(_public_status_json(payload), sort_keys=True, default=str))
        if problems and not report_only:
            raise SystemExit(1)
        return
    print()
    if problems:
        info(f"{problems} issue(s) — see → hints above")
        sys.exit(1)
    ok("All checks passed.")


def cmd_doctor(cfg, args) -> None:
    """Audit the whole stack and report what's broken."""
    inst = getattr(args, "resolved_instance", None)
    json_mode = bool(getattr(args, "json", False))
    report_only = bool(getattr(args, "report_only", False))
    if report_only and not json_mode:
        die("--report-only requires --json; no command was executed")
    runtime_selection = _local_runtime_or_die(json_mode, inst)
    if runtime_selection.remote_only:
        _doctor_remote_only(runtime_selection, json_mode=json_mode,
                            report_only=report_only, inst=inst)
        return
    error = preflight_instance_capability(cfg, inst, "wordpress.cli")
    if error is not None:
        if json_mode:
            payload = {"ok": False, "exit_code": 1, "instance": inst,
                       "checks": [{"section": "preflight", "label": error.message,
                                   "ok": False}]}
            print(json.dumps(_public_status_json(payload), sort_keys=True))
            raise SystemExit(1)
        die(error.message)
    inst_cfg = resolve_instances(cfg)[inst]
    adm = inst_cfg["admin"]
    port = inst_cfg["wordpress_port"]
    problems = 0
    checks: list[dict] = []
    current_section = "summary"
    extension_data = None

    def section(label: str) -> None:
        nonlocal current_section
        current_section = label
        if not json_mode:
            print(f"\n{label}:")

    def note(message: str) -> None:
        if not json_mode:
            info(message)

    # Spec 009: nudge (once, non-disruptive) if machine-state is still in the repo
    # and a per-user base hasn't been adopted. Everything works via fallback until
    # then; this is purely discoverability for `./sb migrate`.
    if (ROOT / "runtime" / "registry.json").exists() and \
            not (BASE / "runtime" / "registry.json").exists():
        note(f"Machine-state is still in the repo. Relocate it under {BASE} with "
             f"`./sb migrate --apply` (spec 009). Harmless to defer.")

    if not json_mode:
        print(f"\nInstance: {inst}  (http://localhost:{port})")

    def check(label: str, ok_: bool, hint: str = "", *, emit: bool = True) -> None:
        nonlocal problems
        row = {"section": current_section, "label": label, "ok": bool(ok_)}
        if not ok_ and hint:
            row["hint"] = hint
        checks.append(row)
        mark = "✓" if ok_ else "✗"
        line = f"  {mark} {label}"
        if not ok_:
            problems += 1
            if hint:
                line += f"\n      → {hint}"
        if emit and not json_mode:
            print(line)

    section("Runtime")
    owner = _core().registry_find_instance(inst)
    runtime_data = None
    runtime_error = ""
    if owner and owner.get("root"):
        runtime_result = runtime_service(cfg).invoke(OperationRequest(
            owner["root"], "status", label=owner.get("label", "default")))
        if isinstance(runtime_result, OperationError):
            runtime_error = runtime_result.message
        else:
            runtime_data = dict(runtime_result.data)
    if runtime_data is None:
        check("runtime status available", False,
              runtime_error or "register this project with ./sb ensure")
    else:
        state = runtime_data.get("state") or runtime_data.get("status")
        healthy = bool(runtime_result.ok) and state not in {"blocked", "drifted",
                                                            "cleanup_incomplete"}
        check("runtime and isolation health", healthy,
              "inspect ./sb status and native recovery state before running payloads")
        for line in runtime_health_lines(runtime_data):
            note("  " + line)

    # PHP extension intent is checked independently of WordPress bootstrap.
    # A configured project must show desired state and all four observation
    # planes; unavailable observations are an honest doctor failure rather than
    # an implicit pass based on a stale cache.
    extension_data = php_extension_status(inst_cfg, instance=inst)
    if extension_data is not None:
        current_section = "PHP extensions"
        check("PHP extension readiness", bool(extension_data.get("ok")),
              hint="inspect the structured extension issues and reconcile every plane",
              emit=False)
        if not json_mode:
            print(_render_php_extension_text(extension_data).lstrip("\n"))

    section("Containers")
    if inst_cfg.get("server") != "herd" and shutil.which("docker") is None:
        check("Docker CLI available", False,
              hint="install Docker Desktop/OrbStack, or set "
                   "controller.local_runtime: none in sandbox.local.yml for a "
                   "remote-only controller")
    ps = compose("ps", "--format", "json", instance=inst,
                 check=False, capture=True)
    containers = []
    for ln in (ps.stdout or "").splitlines():
        try:
            containers.append(json.loads(ln))
        except ValueError:
            pass
    services = {c.get("Service"): c.get("State") for c in containers}
    for svc in ("wp", "db", "mailpit"):
        check(f"{svc} running", services.get(svc) == "running",
              hint=f"./sb up --instance {inst}   (currently: {services.get(svc, 'missing')})")

    section("WordPress")
    r = wpcli(["core", "is-installed"], instance=inst,
              check=False, capture=True)
    check("core installed", r.returncode == 0,
          hint=f"./sb install --instance {inst}")

    section("MCP wiring")
    app_pw = ((cfg.get("instances", {}) or {}).get(inst, {}) or {}
              ).get("app_password", "")
    check("application_password set", bool(app_pw),
          hint=f"./sb install --instance {inst}   (auto-provisions)")
    if app_pw:
        import base64, urllib.request, urllib.error, time as _t
        token = base64.b64encode(
            f"{adm.get('user', 'admin')}:{app_pw}".encode()).decode()

        import ssl as _ssl
        _noverify = _ssl.create_default_context()
        _noverify.check_hostname = False
        _noverify.verify_mode = _ssl.CERT_NONE

        def _rest_probe(url):
            req = urllib.request.Request(url + "/wp-json/wp/v2/users/me")
            req.add_header("Authorization", f"Basic {token}")
            # Local probe — don't fail on the mkcert cert not being in Python's
            # trust store (it's a connectivity/auth check, not a security gate).
            ctx = _noverify if url.startswith("https") else None
            try:
                with urllib.request.urlopen(req, timeout=5, context=ctx) as r:
                    return r.status
            except urllib.error.HTTPError as e:
                return e.code
            except Exception:
                return 0

        # Probe BOTH the canonical site URL and localhost:port. A custom domain
        # makes WP redirect localhost→https://<domain>, which can drop the auth
        # header (→ 403). Auth is fine if EITHER endpoint accepts it. Retry once
        # to ride out the brief window right after the password is provisioned.
        urls = []
        canon = site_url(resolve_instances(cfg).get(inst, {}))
        if canon:
            urls.append(canon)
        urls.append(f"http://localhost:{port}")
        status = 0
        for attempt in range(2):
            for u in urls:
                status = _rest_probe(u)
                if 200 <= status < 300:
                    break
            if 200 <= status < 300:
                break
            _t.sleep(1.5)
        check(f"REST auth works (status {status})", 200 <= status < 300,
              hint=f"rerun ./sb install --instance {inst} to refresh the password")
    check("wp-mcp venv built", (MCP_VENV / "bin" / "python").exists(),
          hint="./sb mcp-install")
    mcp_ok, mcp_detail = _probe_mcp_server()
    mcp_hint = "./sb mcp-install, then restart the MCP client"
    if mcp_detail:
        mcp_hint += f" ({mcp_detail})"
    check("MCP server importable", mcp_ok,
          hint=mcp_hint)

    section("State")
    # Per-project model: the instance maps to a project root in the registry.
    proj_root = owner.get("root") if owner else None
    check(f"project: {proj_root or '—'}", True,
          hint="cd into a plugin repo and run `./sb ensure` to register one")
    if proj_root and _project_declares_plugin_check(proj_root):
        installed = wpcli(["plugin", "is-installed", "plugin-check"],
                          instance=inst, check=False, capture=True)
        active = wpcli(["plugin", "is-active", "plugin-check"],
                       instance=inst, check=False, capture=True)
        check("Plugin Check available", installed.returncode == 0 and active.returncode == 0,
              hint=f"./sb apply --project-dir {proj_root} or remove plugin-check from project config")
    ff = focus_file(inst)
    focus = ff.read_text().strip() if ff.exists() else None
    check(f"focused plugin: {focus or '—'}", True,
          hint="(optional — set with ./sb focus <slug>)")

    section("Domains / proxy")
    from sandbox.core._domains import proxy_health_checks
    proxy_checks = proxy_health_checks(cfg)
    if not proxy_checks:
        note("  (no proxy-managed domains)")
    for pc in proxy_checks:
        check(pc["label"], pc["ok"], hint=pc["hint"])

    from sandbox.core._remote import list_remotes, remote_doctor_checks
    remotes = list_remotes()
    section("Remote targets")
    if not remotes:
        note("  (none configured)")
    for name, remote in sorted(remotes.items()):
        for remote_check in remote_doctor_checks(remote):
            check(f"{name}: {remote_check['label']}", remote_check["ok"],
                  hint=remote_check["hint"])
    if proj_root:
        for label, row_ok, hint in _remote_readiness_doctor_rows(proj_root):
            check(label, row_ok, hint=hint)

    section("Storage pressure")
    for label, pressure_ok, pressure_hint in _storage_pressure_doctor_checks():
        check(label, pressure_ok, hint=pressure_hint)

    section("Linked plugins")
    plug_dir = plugins_dir(inst)
    if plug_dir.exists():
        linked = []
        for entry in sorted(plug_dir.iterdir()):
            if entry.is_symlink():
                linked.append(entry.name)
                tgt = entry.resolve()
                check(f"{entry.name} → {tgt}", tgt.exists(),
                      hint="source missing — re-run `./sb ensure` for the project")
        if not linked:
            note("  (no source-symlinked plugins)")

    section("Credentials")
    local = _local_yaml()
    # FluentBoards — optional but warn if URL saved but unreachable.
    fb = local.get("fluentboards", {}) or {}
    fb_url = fb.get("url", "").rstrip("/")
    if fb_url:
        import urllib.request as _ur, urllib.error as _ue, ssl as _ssl
        _ctx = _ssl.create_default_context()
        _ctx.check_hostname = False
        _ctx.verify_mode = _ssl.CERT_NONE
        try:
            req = _ur.Request(fb_url, method="HEAD")
            with _ur.urlopen(req, timeout=5, context=_ctx):
                fb_ok = True
        except Exception:
            fb_ok = False
        check(f"FluentBoards reachable ({fb_url})", fb_ok,
              hint="check the URL in sandbox.local.yml or re-run `./sb connect fb`")
    else:
        note("  FluentBoards not configured (optional — ./sb connect fb)")

    # GitHub org
    gh_org = (local.get("defaults", {}) or {}).get("github_org", "").strip()
    check("github_org set", bool(gh_org),
          hint="run `./sb connect gh` to pick your GitHub organization")

    # .env.local exists and is chmod 600
    if SECRETS_ENV.exists():
        mode = oct(SECRETS_ENV.stat().st_mode)[-3:]
        check(f".env.local permissions ({mode})", mode == "600",
              hint=f"run: chmod 600 {SECRETS_ENV}")
    else:
        note("  .env.local not yet created (run `./sb connect` to populate)")

    if json_mode:
        payload = {"ok": problems == 0, "exit_code": 0 if problems == 0 else 1,
                   "instance": inst, "checks": checks,
                   "local_runtime": runtime_selection.to_dict()}
        if extension_data is not None:
            payload["php_extensions"] = extension_data
        print(json.dumps(_public_status_json(payload), sort_keys=True, default=str))
        if problems and not report_only:
            raise SystemExit(1)
        return
    print()
    if problems:
        info(f"{problems} issue(s) — see → hints above")
        sys.exit(1)
    ok("All checks passed.")

def cmd_smoke(cfg, args) -> None:
    """Exercise real captured CLI startup, reuse, URL health, and data restart."""
    import tempfile
    import urllib.request
    from urllib.parse import urlsplit
    from sandbox.services.environment import compatible_subprocess_environment

    smoke_base = Path.home() / ".sandbox" / "smoke"
    smoke_base.mkdir(parents=True, exist_ok=True)
    project = Path(tempfile.mkdtemp(prefix="sb-smoke-", dir=smoke_base)).resolve()
    (project / "sandbox.config.json").write_text(json.dumps({"slug": "smoke-test", "plugins": {}}))
    environment = compatible_subprocess_environment({"SANDBOX_HOME": str(BASE)})
    problems = []
    instance = None

    def check(label, passed, hint=""):
        print(f"{'PASS' if passed else 'FAIL'} {label}" + (f": {hint}" if hint and not passed else ""), flush=True)
        if not passed:
            problems.append(label)

    def cli(*argv, timeout=180):
        # Exercise the same captured-output interface used by project scripts.
        # Progress and credentials stay private; print only the checks below.
        return subprocess.run([str(ROOT / 'sb'), *argv], stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            env=environment, timeout=timeout, check=False)

    def ensure():
        result = cli('ensure', '--local', '--project-dir', str(project), '--json')
        try:
            entry = json.loads(result.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            raise RuntimeError('ensure_response_invalid') from None
        if result.returncode or not isinstance(entry, dict) or not entry.get('instance'):
            error = entry.get('error') if isinstance(entry, dict) else None
            code = error.get('code') if isinstance(error, dict) else None
            raise RuntimeError(code if isinstance(code, str) and re.fullmatch(r'[a-z_]{1,80}', code)
                else 'ensure_failed')
        if str(entry.get('url', '')).startswith('http://localhost:'):
            from sandbox.core._remote import redact_text
            # Every gate of the clean-URL path says why it fell back; show
            # each one, not only the Caddy start failures.
            markers = ('proxy is running but', 'proxy startup failed', 'proxy container did not start',
                       'clean URLs need', 'clean-URL helper', 'resolution', 'clean URL', 'localhost')
            for line in (result.stdout + '\n' + result.stderr).splitlines():
                if any(marker in line for marker in markers):
                    print('Startup route diagnostic: ' + redact_text(line)[:1200], flush=True)
        return entry

    def wp(*argv):
        result = cli('wp', '--local', '--instance', instance, '--timeout', '30', '--', *argv, timeout=45)
        if result.returncode:
            raise RuntimeError('wordpress_cli_failed')
        return result.stdout.strip()

    def verify(entry, stage):
        url = entry.get('url', '').rstrip('/')
        check(stage + ': same instance', entry.get('instance') == instance)
        check(stage + ': WordPress installed', wp('core', 'is-installed') == '')
        for option in ('home', 'siteurl'):
            check(stage + ': ' + option + ' matches advertised URL', wp('option', 'get', option).rstrip('/') == url)
        check(stage + ': retained data', wp('option', 'get', 'sandbox_smoke_marker') == project.name)
        # The default clean-URL path must work; localhost alone is not proof.
        check(stage + ': clean URL advertised', bool(urlsplit(url).hostname)
            and urlsplit(url).hostname not in {'localhost', '127.0.0.1', '::1'})
        if urlsplit(url).hostname in {'localhost', '127.0.0.1', '::1'}:
            from sandbox.core._domains import sandbox_caddy_health
            from sandbox.core import load_config
            route_health = sandbox_caddy_health(load_config(),
                domains=(entry.get('domain') or instance + '.tst',))
            print('Route health: ' + json.dumps(_public_status_json(route_health), sort_keys=True), flush=True)
        rest_url = url + '/wp-json/?sandbox-smoke=1'
        try:
            with urllib.request.urlopen(rest_url, timeout=15) as response:
                body = response.read(1024 * 1024 + 1)
                payload = json.loads(body) if len(body) <= 1024 * 1024 else None
                ready = response.status == 200 and isinstance(payload, dict) and 'namespaces' in payload
        except Exception:
            ready = False
        check(stage + ': canonical REST with query string', ready)

    print('Sandbox real WordPress lifecycle smoke', flush=True)
    print('Disposable project: ' + str(project), flush=True)
    stage = 'captured CLI startup'
    try:
        entry = ensure(); instance = entry['instance']
        check(stage, True)
        saved = cli('snapshot', 'smoke-before-marker', '--instance', instance, '--db-only')
        if saved.returncode:
            raise RuntimeError('fixture_snapshot_failed')
        wp('option', 'update', 'sandbox_smoke_marker', project.name)
        verify(entry, 'fresh')
        stage = 'repeated ensure'
        verify(ensure(), 'reuse')
        stage = 'restart with retained data'
        stopped = cli('down', '--instance', instance)
        if stopped.returncode:
            raise RuntimeError('stop_failed')
        verify(ensure(), 'restart')
    except (RuntimeError, OSError, subprocess.SubprocessError) as error:
        code = str(error) if isinstance(error, RuntimeError) else type(error).__name__
        check(stage, False, code)
    finally:
        # Use the normal owner-aware deletion path, including route cleanup.
        owner = _core().registry_get(str(project))
        if owner:
            owned_name = owner.get('instance')
            owned = owner.get('root') == str(project) and isinstance(owned_name, str) and (
                instance is None or owned_name == instance)
            if owned:
                result = cli('instance', 'delete', owned_name, '--local', '--yes')
                cleaned = result.returncode == 0 and _core().registry_get(str(project)) is None
            else:
                cleaned = False
        else:
            cleaned = instance is None
        check('owned fixture cleanup', cleaned)
        if cleaned:
            shutil.rmtree(project)
    if problems:
        die(f"WordPress lifecycle smoke failed ({len(problems)} checks)")
    ok('WordPress lifecycle smoke passed.')

def cmd_update(cfg, args) -> None:
    """`git pull --ff-only` the project repo this instance tracks (per-project
    model: the registry maps the instance to a project root, which IS the
    plugin's git checkout)."""
    inst = args.resolved_instance
    owner = _core().registry_find_instance(inst)
    root = owner.get("root") if owner else None
    if not root:
        # Graceful (like cmd_status/cmd_doctor) — `main` is never registered,
        # and bare `./sb update` resolves to main.
        info(f"no project registered for instance '{inst}' — cd into a plugin "
             f"repo and run `./sb ensure` first, or pass --instance <project>.")
        return
    src = Path(root)
    if not (src / ".git").exists():
        info(f"{src} is not a git repo — nothing to pull")
        return
    print(f"▸ {src.name}  ({src})")
    run(["git", "-C", str(src), "pull", "--ff-only"], check=False)
    ok("Done.")

def cmd_open(cfg, args) -> None:
    owner = _core().registry_find_instance(args.resolved_instance)
    if owner and owner.get("kind") == "compose":
        if args.what == "mail":
            die("generic Compose instances do not provide a mailpit capability")
        url = owner.get("url") or f"http://127.0.0.1:{owner.get('http_port')}"
        opener = "open" if sys.platform == "darwin" else "xdg-open"
        run([opener, url], check=False)
        return
    inst_cfg = resolve_instances(cfg)[args.resolved_instance]
    mailpit = inst_cfg["mailpit_port"]

    base_url = site_url(inst_cfg)
    if owner:
        admin_url = owner.get("login_url") or owner.get("admin_url") or f"{base_url}/wp-admin/"
        site_url_val = owner.get("url") or base_url
    else:
        admin_url = f"{base_url}/wp-admin/"
        site_url_val = base_url

    targets = {
        "admin": admin_url,
        "site": site_url_val,
        "mail": f"http://localhost:{mailpit}",
    }
    url = targets.get(args.what or "admin")
    if not url:
        die(f"unknown target '{args.what}'. Try: admin | site | mail")
    opener = "open" if sys.platform == "darwin" else "xdg-open"
    run([opener, url], check=False)


def configure_parser(sub) -> None:
    """Register the lifecycle command parsers owned by this module.

    The CLI keeps a compatibility bridge for commands whose historical
    parsers have not moved yet.  Lifecycle is the first touched surface to
    own both its handlers and parser definitions, so future lifecycle flags
    do not grow the central composition root.
    """
    up = sub.add_parser("up", help="Boot the docker stack")
    up.add_argument(
        "--json", action="store_true",
        help="emit one machine-readable success envelope",
    )
    sub.add_parser("down", help="Stop the stack")
    status = sub.add_parser("status", help="Show container + project status")
    status.add_argument(
        "--refresh", action="store_true",
        help="force a fresh runtime observation (never use a cached snapshot)",
    )
    status.add_argument(
        "--stats", action="store_true",
        help="include a bounded point-in-time CPU, memory, and PID snapshot (local only)",
    )
    logs = sub.add_parser("logs", help="Read a bounded WP + DB log snapshot")
    for parser in (status, logs):
        parser.add_argument("--project-dir", default=None)
        target = parser.add_mutually_exclusive_group()
        target.add_argument("--local", action="store_true")
        target.add_argument("--remote")
        parser.add_argument("--workspace")
        parser.add_argument("--json", action="store_true")
    logs.add_argument("--lines", "--tail", dest="lines", type=int, default=200,
                      help="number of recent log lines (1-1000; --tail is an alias; default 200)")
    logs.add_argument("--since", default=None,
                      help="only logs since an RFC 3339 timestamp or Unix seconds")
    logs.add_argument("--follow", action="store_true",
                      help="keep streaming after the bounded initial snapshot")
    sub.add_parser("shell", help="Bash into the WP container")
    sub.add_parser("install", help="Install WP + create admin user")
    doctor = sub.add_parser(
        "doctor",
        help="Audit one local instance plus controller health (use --instance/--label)",
        epilog=(
            "Doctor runs on the local controller. It supports --instance, --label, and "
            "--json; it does not accept --project-dir, --local, or --remote. For a "
            "specific project, run from that directory or resolve its instance with "
            "`sb instances --project-dir DIR --json` and pass --instance NAME."
        ),
    )
    doctor.add_argument("--json", action="store_true")
    doctor.add_argument(
        "--report-only", action="store_true",
        help="with --json, keep completed findings in the document but exit 0; preflight failures still fail",
    )
    sub.add_parser("smoke", help="Self-test: boot a fresh instance, REST probe, tear down")
    sub.add_parser("update", help="git pull the project repo this instance tracks")
    op = sub.add_parser("open", help="Open admin / site / mailpit in browser")
    op.add_argument("what", nargs="?", default="admin",
                    choices=["admin", "site", "mail"])

register({
    'up': cmd_up,
    'down': cmd_down,
    'status': cmd_status,
    'logs': cmd_logs,
    'shell': cmd_shell,
    'install': cmd_install,
    'smoke': cmd_smoke,
    'doctor': cmd_doctor,
    'update': cmd_update,
    'open': cmd_open,
})
