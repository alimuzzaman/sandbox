"""Probe, exec, heal and destroy a native target without a container engine.

Each operation takes its collaborators as arguments (the RexEnv client, the login
unit controller, an HTTP probe, a route remover), so callers choose where they
run and tests can stub them. Defaults act on this host.

Ownership rules:

* ``rexenv-site`` services are Sandbox's: started, stopped and deleted here, but
  deleted only when RexEnv reports the recorded ``site_id``.
* ``upstream`` services belong to someone else: probed, never started, stopped,
  exec'd into or deleted. Destroy reports them as ``upstream_preserved``.
* ``login-gate`` is ``sandbox-login@<target>.service`` (``login_unit``).
"""
from __future__ import annotations

import os
import shutil
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable, Sequence

from sandbox.hosting.native.models import (
    KIND_LOGIN_GATE, KIND_REXENV_SITE, KIND_UPSTREAM, NativeHostingError, NativeServiceSpec,
    NativeTargetRecord, validate_http_path, validate_upstream_url, validate_wp_dir,
)

HTTP_PROBE_TIMEOUT_SECONDS = 5.0
MAX_EXEC_SECONDS = 3600
_RUNNING = {"running", "started", "up", "active"}
_STOPPED = {"stopped", "inactive", "down", "exited", "failed"}


# -- collaborators ------------------------------------------------------------------

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


def loopback_http_probe(url: str, *, timeout: float = HTTP_PROBE_TIMEOUT_SECONDS) -> int:
    """GET a loopback URL with no proxy and no redirects; returns the HTTP status."""
    parts = urllib.parse.urlsplit(url) if isinstance(url, str) else None
    if parts is None or parts.query or parts.fragment or "?" in url or "#" in url:
        raise NativeHostingError("native_target_invalid", "probe URL must be http://127.0.0.1:<port>/<path>")
    validate_upstream_url(f"{parts.scheme}://{parts.netloc}")
    validate_http_path(parts.path or "/", "probe path")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)
    try:
        with opener.open(urllib.request.Request(url, method="GET"), timeout=timeout) as response:
            return int(response.status)
    except urllib.error.HTTPError as exc:
        return int(exc.code)


def remove_owned_wp_dir(path: str) -> dict:
    """Delete a Sandbox-owned ``wp_dir``; refuses a symlink or a path that resolves elsewhere."""
    path = validate_wp_dir(path)
    if not os.path.lexists(path):
        return {"path": path, "removed": False, "state": "absent"}
    if os.path.islink(path) or os.path.realpath(path) != path or not os.path.isdir(path):
        raise NativeHostingError("wp_dir_unsafe", f"{path} is not a plain directory; left in place")
    shutil.rmtree(path)
    if os.path.lexists(path):
        raise NativeHostingError("wp_dir_still_present", f"{path} is still present after removal")
    return {"path": path, "removed": True, "state": "absent"}


def _rex_client(rex_client):
    if rex_client is not None:
        return rex_client
    from sandbox.runtimes.rexenv.client import RexClient
    return RexClient()


def _login_controller(login_controller):
    if login_controller is not None:
        return login_controller
    from sandbox.hosting.native.login_unit import LoginUnitController
    return LoginUnitController()


def _rex_code(exc: Exception) -> str:
    return getattr(exc, "code", None) or "rexenv_failed"


def _not_found(exc: Exception) -> bool:
    """``rex: site not found`` (exit 1) is the only reply read as absent."""
    return getattr(exc, "code", None) == "rexenv_failed" and "not found" in str(exc).lower()


def _site_view(reply: object) -> dict:
    """``site_id`` and state from ``rex --json site info``; tolerant of a ``site`` wrapper."""
    data = reply.get("site") if isinstance(reply, dict) and isinstance(reply.get("site"), dict) else reply
    if not isinstance(data, dict):
        return {"site_id": None, "state": "unknown"}
    site_id = data.get("id", data.get("site_id"))
    raw = data.get("status", data.get("state"))
    state = str(raw).lower() if isinstance(raw, str) else "unknown"
    if state in _RUNNING:
        state = "running"
    elif state in _STOPPED:
        state = "stopped"
    return {"site_id": None if site_id is None else str(site_id), "state": state}


def _site_info(client, service: NativeServiceSpec) -> dict:
    """``{"state": running|stopped|absent|unknown|error, "site_id": ...}``."""
    try:
        reply = client.rex("site", "info", service.native_name)
    except Exception as exc:  # RexError or a broken client: report, never guess.
        if _not_found(exc):
            return {"state": "absent", "site_id": None}
        return {"state": "error", "site_id": None, "code": _rex_code(exc)}
    return _site_view(reply)


def _site_row(service: NativeServiceSpec, info: dict) -> dict:
    matches = service.site_id is not None and info.get("site_id") == service.site_id
    row = {"name": service.name, "kind": service.kind, "native_name": service.native_name,
           "state": info["state"], "site_id_match": matches,
           "healthy": info["state"] == "running" and matches}
    if info.get("code"):
        row["code"] = info["code"]
    return row


def _upstream_row(service: NativeServiceSpec, http_probe) -> dict:
    url = service.upstream_url + service.health_path
    row = {"name": service.name, "kind": service.kind, "url": url, "managed_by": "external"}
    try:
        status = http_probe(url, timeout=HTTP_PROBE_TIMEOUT_SECONDS)
    except Exception as exc:
        return {**row, "state": "unreachable", "healthy": False, "error": type(exc).__name__}
    healthy = type(status) is int and 200 <= status < 300
    return {**row, "state": "healthy" if healthy else "unhealthy", "http_status": status,
            "healthy": healthy}


def _gate_row(record: NativeTargetRecord, service: NativeServiceSpec, unit_status) -> dict:
    try:
        status = unit_status(record.target_name)
    except Exception as exc:
        status = {"state": "unknown", "error": getattr(exc, "code", type(exc).__name__)}
    row = {"name": service.name, "kind": service.kind, "unit": record.login_unit,
           "login_port": record.login_port, "state": status.get("state", "unknown"),
           "healthy": status.get("state") == "active"}
    if status.get("error"):
        row["error"] = status["error"]
    return row


# -- operations ---------------------------------------------------------------------

def probe_native_target(record: NativeTargetRecord, *, rex_client=None, http_probe=None,
                        unit_status: Callable[[str], dict] | None = None) -> dict:
    """Read-only health of every service in the record."""
    rows = []
    client = _rex_client(rex_client) if record.services_of(KIND_REXENV_SITE) else None
    if record.login_gate() is not None and unit_status is None:
        unit_status = _login_controller(None).status
    probe = http_probe or loopback_http_probe
    for service in record.services:
        if service.kind == KIND_REXENV_SITE:
            rows.append(_site_row(service, _site_info(client, service)))
        elif service.kind == KIND_UPSTREAM:
            rows.append(_upstream_row(service, probe))
        else:
            rows.append(_gate_row(record, service, unit_status))
    return {"ok": all(row["healthy"] for row in rows), "action": "probe",
            "target": record.key, "incarnation_id": record.incarnation_id,
            "runtime_kind": record.runtime_kind, "services": rows}


def exec_native_service(record: NativeTargetRecord, service_name: str, argv: Sequence[str], *,
                        rex_client, key: str, timeout: int = 300):
    """``sb host exec`` on a native target: ``rexenv-site`` only, through ``RexClient.run``."""
    service = record.service(service_name)
    if service is None:
        raise NativeHostingError("unknown_native_service", f"{record.key} has no service {service_name}")
    if service.kind != KIND_REXENV_SITE:
        raise NativeHostingError("unsupported_native_exec",
                                 f"{service_name} is a {service.kind} service; Sandbox does not run "
                                 "commands inside services it does not own")
    if not isinstance(argv, (list, tuple)) or not argv \
            or not all(isinstance(item, str) and "\x00" not in item for item in argv):
        raise NativeHostingError("native_exec_invalid", "argv must be a non-empty list of strings")
    if type(timeout) is not int or not 1 <= timeout <= MAX_EXEC_SECONDS:
        raise NativeHostingError("native_exec_invalid", f"timeout must be 1 to {MAX_EXEC_SECONDS} seconds")
    if not isinstance(key, str) or not key.strip():
        raise NativeHostingError("native_exec_invalid", "a job or request key is required")
    if rex_client is None:
        raise NativeHostingError("native_exec_invalid", "a RexEnv client is required")
    return rex_client.run(key, list(argv), cwd=service.wp_dir, timeout=timeout,
                          paths=site_php_paths(service))


def site_php_paths(service) -> tuple[str, ...]:
    """RexEnv's PHP build for the site, first on the run unit's PATH.

    The host's ``php`` may lack mysqli, and ``wp`` is a phar run by whichever
    ``php`` PATH finds first.
    """
    from sandbox.runtimes.rexenv.client import RexError, php_paths
    try:
        return php_paths(service.php_version)
    except RexError as exc:
        raise NativeHostingError(exc.code, str(exc)) from exc


def _failure(result: dict, code: str, message: str) -> dict:
    result.update(ok=False, code=code, error=message)
    return result


def destroy_native_target(record: NativeTargetRecord, *, rex_client=None, login_controller=None,
                          route_remover: Callable[[NativeTargetRecord], object] | None = None,
                          wp_dir_remover: Callable[[str], object] | None = None) -> dict:
    """Remove a native target: routes, then the login unit, then owned sites.

    Every precondition is checked before the first effect. A step that fails stops
    the run; everything done so far was idempotent, so a re-run finishes it.
    ``upstream`` services are never touched and are listed as ``upstream_preserved``.
    """
    sites = record.services_of(KIND_REXENV_SITE)
    upstreams = record.services_of(KIND_UPSTREAM)
    result = {"ok": True, "action": "destroy", "target": record.key,
              "incarnation_id": record.incarnation_id, "runtime_kind": record.runtime_kind,
              "steps": [], "upstream_preserved": [service.name for service in upstreams]}
    missing = [service.name for service in sites if service.site_id is None]
    if missing:
        return _failure(result, "site_id_missing",
                        f"no recorded site_id for {', '.join(missing)}; nothing removed")
    if record.routes and route_remover is None:
        return _failure(result, "route_remover_required",
                        "the target has front-door routes and no route remover; nothing removed")
    client = _rex_client(rex_client) if sites else None
    controller = _login_controller(login_controller) if record.login_gate() is not None else None
    remove_dir = wp_dir_remover or remove_owned_wp_dir

    if record.routes:
        try:
            outcome = route_remover(record)
        except Exception as exc:
            return _failure(result, getattr(exc, "code", "route_removal_failed"),
                            f"front-door routes for {record.incarnation_id} were not removed")
        result["steps"].append({"step": "routes", "incarnation_id": record.incarnation_id,
                                "routes": [route.name for route in record.routes],
                                "outcome": outcome})

    if controller is not None:
        try:
            outcome = controller.remove(record.target_name)
        except Exception as exc:
            return _failure(result, getattr(exc, "code", "login_unit_remove_failed"),
                            f"{record.login_unit} was not removed")
        result["steps"].append({"step": "login-gate", "unit": record.login_unit,
                                "was": outcome.get("was") if isinstance(outcome, dict) else None})

    for service in sites:
        step = {"step": "rexenv-site", "name": service.name, "native_name": service.native_name,
                "site_id": service.site_id}
        info = _site_info(client, service)
        if info["state"] == "error":
            return _failure(result, info["code"], f"could not read {service.native_name}; left in place")
        if info["state"] != "absent":
            if info["site_id"] != service.site_id:
                return _failure(result, "site_id_mismatch",
                                f"{service.native_name} reports a different site_id; left in place")
            try:
                # Without --yes rex asks on stdin and aborts.
                client.rex("site", "delete", service.native_name, "--yes")
            except Exception as exc:
                if not _not_found(exc):
                    return _failure(result, _rex_code(exc), f"{service.native_name} was not deleted")
            again = _site_info(client, service)
            if again["state"] != "absent":
                return _failure(result, "site_delete_unconfirmed",
                                f"{service.native_name} is still listed after delete; wp_dir kept")
            step["site"] = "deleted"
        else:
            step["site"] = "absent"
        try:
            step["wp_dir"] = remove_dir(service.wp_dir)
        except Exception as exc:
            result["steps"].append(step)
            return _failure(result, getattr(exc, "code", "wp_dir_remove_failed"),
                            f"{service.wp_dir} was not removed")
        result["steps"].append(step)
    return result


def heal_native_target(record: NativeTargetRecord, *, rex_client=None, login_controller=None,
                       http_probe=None) -> dict:
    """Start stopped owned services; report, never touch, an unhealthy ``upstream``.

    Heal never creates, recreates or deletes anything: an absent site or an
    uninstalled unit is reported for apply to fix.
    """
    rows = []
    client = _rex_client(rex_client) if record.services_of(KIND_REXENV_SITE) else None
    controller = _login_controller(login_controller) if record.login_gate() is not None else None
    probe = http_probe or loopback_http_probe
    for service in record.services:
        if service.kind == KIND_REXENV_SITE:
            info = _site_info(client, service)
            row = _site_row(service, info)
            row["action"] = "none"
            if info["state"] == "stopped" and row["site_id_match"]:
                try:
                    client.rex("site", "start", service.native_name)
                    row["action"] = "started"
                except Exception as exc:
                    row.update(action="start_failed", code=_rex_code(exc))
                row.update({key: value for key, value in
                            _site_row(service, _site_info(client, service)).items()
                            if key in ("state", "site_id_match", "healthy")})
            elif info["state"] != "absent" and not row["site_id_match"] and info["state"] != "error":
                row["code"] = "site_id_mismatch"
            rows.append(row)
        elif service.kind == KIND_UPSTREAM:
            row = _upstream_row(service, probe)
            row["action"] = "none"
            if not row["healthy"]:
                row["note"] = "externally managed; Sandbox does not restart it"
            rows.append(row)
        else:
            row = _gate_row(record, service, controller.status)
            row["action"] = "none"
            if row["state"] in ("inactive", "failed"):
                try:
                    status = controller.start(record.target_name)
                    row.update(action="started", state=status.get("state", "unknown"),
                               healthy=status.get("state") == "active")
                except Exception as exc:
                    row.update(action="start_failed", code=getattr(exc, "code", type(exc).__name__))
            rows.append(row)
    return {"ok": all(row["healthy"] for row in rows), "action": "heal", "target": record.key,
            "incarnation_id": record.incarnation_id, "runtime_kind": record.runtime_kind,
            "services": rows,
            "restarted": [row["name"] for row in rows if row["action"] == "started"]}
