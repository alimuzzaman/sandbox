"""``sb host heal`` (spec 066): restart hosted services that gave up.

A hosted container whose ``on-failure`` restart policy ran out of retries
(typically after the disk filled) stays exited until someone starts it. Heal
lists exactly those containers and, only with ``--confirm`` and only while free
space is strictly above the remote's storage floor, starts them again. It never
recreates, pulls, rebuilds or deletes anything.

Native targets (``runtime_kind: "native"``, docs/research/rexenv-runtime.md
section 7) have no containers: :func:`heal_native_targets` starts a stopped
Sandbox-owned ``rexenv-site`` or ``sandbox-login@<target>.service`` through
``sandbox.hosting.native.services.heal_native_target``, without ``docker``, and
only reports an unhealthy ``upstream`` someone else runs. ``run`` takes that
path only when the caller passes ``native_records``.
"""
from __future__ import annotations

import json
import re
import shlex
import urllib.parse

from sandbox.core._remote import ssh_run
from sandbox.resources.storage_floor import GB, floor_bytes, remote_free_space

HOSTED_PREFIX = "sandbox-host-"
_ID = re.compile(r"^[0-9a-f]{12,64}$")
_INVENTORY = ("ids=$(docker ps -aq --filter status=exited --filter "
              "label=com.docker.compose.project) || exit $?; "
              "if [ -z \"$ids\" ]; then echo '[]'; else docker inspect $ids; fi")


def select_candidates(inventory, *, project: str | None = None,
                      environment: str | None = None) -> list[dict]:
    wanted = None
    if project and environment:
        wanted = f"{HOSTED_PREFIX}{project}-{environment}"
    picked = []
    for item in inventory or ():
        if not isinstance(item, dict):
            continue
        labels = (item.get("Config") or {}).get("Labels") or {}
        compose = labels.get("com.docker.compose.project") if isinstance(labels, dict) else None
        if not isinstance(compose, str) or not compose.startswith(HOSTED_PREFIX):
            continue
        if wanted is not None and compose != wanted:
            continue
        if project and wanted is None and not compose.startswith(f"{HOSTED_PREFIX}{project}-"):
            continue
        state = item.get("State") or {}
        policy = (item.get("HostConfig") or {}).get("RestartPolicy") or {}
        maximum = policy.get("MaximumRetryCount")
        count = item.get("RestartCount")
        if (state.get("Status") != "exited" or policy.get("Name") != "on-failure"
                or type(state.get("ExitCode")) is not int or state["ExitCode"] <= 0):
            continue
        if type(maximum) is not int or maximum <= 0 or type(count) is not int \
                or count < maximum:
            continue
        cid = str(item.get("Id") or "")
        picked.append({"id": cid, "container": str(item.get("Name") or "").lstrip("/") or cid[:12],
                       "project": compose, "restart_count": count, "max_retries": maximum,
                       "exit_code": state.get("ExitCode")})
    return picked


def _inventory(remote: dict):
    try:
        result = ssh_run(remote, _INVENTORY, timeout=60)
    except Exception:
        return None
    if getattr(result, "returncode", 1) != 0:
        return None
    try:
        data = json.loads(getattr(result, "stdout", "") or "")
    except ValueError:
        return None
    return data if isinstance(data, list) else None


def _storage(remote: dict, *, owned_native: bool = False) -> dict:
    configured = remote.get("storage_floor_gb")
    floor = floor_bytes(remote) or 0
    valid = configured is None or type(configured) is int and configured >= 0
    # A native host has no /var/lib/docker; measure the RexEnv data root instead.
    space = remote_free_space(remote, owned_native=True) if owned_native else remote_free_space(remote)
    free = space.get("free_bytes")
    return {"free_bytes": free, "floor_bytes": floor,
            "above_floor": valid and space.get("status") == "complete" and type(free) is int and free > floor}


def run(remote: dict, *, project: str | None = None, environment: str | None = None,
        confirm: bool = False, native_records=None, collaborators=None, http_probe=None) -> dict:
    """Heal hosted services; ``native_records`` selects the native path (no ``docker``)."""
    if native_records is not None:
        return heal_native_targets(remote, native_records, project=project, environment=environment,
                                   confirm=confirm, collaborators=collaborators, http_probe=http_probe)
    inventory = _inventory(remote)
    if inventory is None:
        return {"ok": False, "action": "heal", "code": "inventory_unavailable",
                "error": "could not list hosted containers on the remote"}
    candidates = select_candidates(inventory, project=project, environment=environment)
    storage = _storage(remote)
    result = {"ok": True, "action": "heal", "dry_run": not confirm,
              "storage": storage, "candidates": candidates, "restarted": []}
    if not confirm or not candidates:
        return result
    if not storage["above_floor"]:
        return {**result, "ok": False, "code": "storage_floor_not_clear",
                "error": "free space is not above the storage floor; reclaim space first"}
    # Re-select immediately before acting: only what is still exhausted and
    # was in the preview gets started.
    again = _inventory(remote)
    if again is None:
        return {**result, "ok": False, "code": "inventory_unavailable",
                "error": "could not re-list hosted containers on the remote"}
    still = {c["id"] for c in select_candidates(again, project=project, environment=environment)}
    targets = [c for c in candidates if c["id"] in still and _ID.fullmatch(c["id"])]
    storage = result["storage"] = _storage(remote)
    if not storage["above_floor"]:
        return {**result, "ok": False, "code": "storage_floor_not_clear",
                "error": "free space is not above the storage floor; reclaim space first"}
    if targets:
        started = ssh_run(remote, "docker start " + " ".join(shlex.quote(c["id"]) for c in targets),
                timeout=120)
    for target in targets:
        probe = ssh_run(remote, "docker inspect --format '{{.State.Status}}' "
                        + shlex.quote(target["id"]), timeout=30)
        state = (getattr(probe, "stdout", "") or "").strip() or "unknown"
        result["restarted"].append({"container": target["container"], "state": state})
    result["ok"] = (not targets or getattr(started, "returncode", 1) == 0) and all(
        item["state"] == "running" for item in result["restarted"])
    return result


# -- native targets ---------------------------------------------------------------

# Runs on the target host: one GET with no proxy and no redirects (as
# ``native.services.loopback_http_probe``); prints the HTTP status.
_PROBE_PROGRAM = """import sys, urllib.error, urllib.request
class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect)
try:
    with opener.open(urllib.request.Request(sys.argv[1], method="GET"), timeout=float(sys.argv[2])) as reply:
        print(reply.status)
except urllib.error.HTTPError as exc:
    print(exc.code)
"""


def remote_http_probe(run):
    """An ``http_probe`` for upstream health that runs on the target host through ``run``."""
    from sandbox.hosting.native.models import NativeHostingError, validate_http_path, validate_upstream_url

    def probe(url: str, *, timeout: float) -> int:
        parts = urllib.parse.urlsplit(url) if isinstance(url, str) else None
        if parts is None or parts.query or parts.fragment or "?" in url or "#" in url:
            raise NativeHostingError("native_target_invalid", "probe URL must be http://127.0.0.1:<port>/<path>")
        validate_upstream_url(f"{parts.scheme}://{parts.netloc}")
        validate_http_path(parts.path or "/", "probe path")
        command = shlex.join(["python3", "-I", "-c", _PROBE_PROGRAM, url, str(float(timeout))])
        result = run(command, int(timeout) + 15, None)
        status = (getattr(result, "stdout", "") or "").strip()
        if getattr(result, "returncode", 1) != 0 or not status.isdigit():
            raise NativeHostingError("probe_failed", f"{url} did not answer")
        return int(status)
    return probe


def _parse_native(item):
    from sandbox.hosting.native.models import NativeTargetRecord
    return item if isinstance(item, NativeTargetRecord) else NativeTargetRecord.from_json(item)


def native_records_for(state: dict, remote_name: str) -> tuple[list, list[dict]]:
    """``(native records, refused rows)`` from host state for one remote; Compose records are skipped."""
    from sandbox.hosting import destroy
    records, refused = [], []
    prefix = f"{remote_name}/"
    for key, record in sorted((state.get("hosts") or {}).items()):
        parts = key.split("/")
        if not key.startswith(prefix) or len(parts) != 3 or not destroy.is_native_record(record):
            continue
        try:
            records.append(destroy.native_target(record, parts[1], parts[2]))
        except destroy.DestroyError as exc:
            refused.append({"target": key, "code": exc.code})
    return records, refused


def _native_candidates(probe: dict) -> list[dict]:
    rows = []
    for row in probe["services"]:
        stopped_site = row["kind"] == "rexenv-site" and row["state"] == "stopped" and row["site_id_match"]
        stopped_gate = row["kind"] == "login-gate" and row["state"] in ("inactive", "failed")
        if stopped_site or stopped_gate:
            rows.append({"target": probe["target"], "service": row["name"], "kind": row["kind"],
                         "state": row["state"]})
    return rows


def heal_native_targets(remote: dict, records, *, project: str | None = None,
                        environment: str | None = None, confirm: bool = False,
                        collaborators=None, http_probe=None) -> dict:
    """List, and with ``confirm`` start, stopped owned services of native targets.

    Same gates as the container path: a dry run without ``confirm``, and starts
    only while free space is above the storage floor. ``upstream`` services are
    probed and reported, never started.
    """
    from sandbox.hosting import destroy
    from sandbox.hosting.native.models import NativeHostingError
    from sandbox.hosting.native.services import heal_native_target, probe_native_target
    try:
        parsed = [_parse_native(item) for item in records]
    except NativeHostingError as exc:
        return {"ok": False, "action": "heal", "runtime_kind": "native", "code": exc.code,
                "error": "a native target record is invalid"}
    parsed = [record for record in parsed
              if (project is None or record.project == project)
              and (environment is None or record.environment == environment)]
    run_shell = destroy.ssh_shell(remote)
    rex_client, controller, _remover = collaborators or destroy.native_collaborators(run_shell)
    probe = http_probe or remote_http_probe(run_shell)
    observed = [probe_native_target(record, rex_client=rex_client, http_probe=probe,
                                    unit_status=controller.status) for record in parsed]
    candidates = [row for view in observed for row in _native_candidates(view)]
    unhealthy = [{"target": view["target"], "service": row["name"], "state": row["state"]}
                 for view in observed for row in view["services"]
                 if row["kind"] == "upstream" and not row["healthy"]]
    storage = _storage(remote, owned_native=True)
    result = {"ok": True, "action": "heal", "runtime_kind": "native", "dry_run": not confirm,
              "storage": storage, "candidates": candidates, "upstream_unhealthy": unhealthy,
              "restarted": []}
    if not confirm or not candidates:
        return result
    if not storage["above_floor"]:
        return {**result, "ok": False, "code": "storage_floor_not_clear",
                "error": "free space is not above the storage floor; reclaim space first"}
    wanted = {row["target"] for row in candidates}
    failed = False
    for record in parsed:
        if record.key not in wanted:
            continue
        healed = heal_native_target(record, rex_client=rex_client, login_controller=controller,
                                    http_probe=probe)
        for row in healed["services"]:
            if row["action"] == "started":
                result["restarted"].append({"target": record.key, "service": row["name"],
                                            "state": row["state"]})
                failed = failed or not row["healthy"]
            elif row["action"] == "start_failed":
                result["restarted"].append({"target": record.key, "service": row["name"],
                                            "state": "start_failed", "code": row.get("code")})
                failed = True
    result["ok"] = not failed
    return result


def _render_native(result: dict, lines: list[str]) -> str:
    candidates = result.get("candidates") or []
    if not candidates:
        lines.append("no native service is stopped")
    for item in candidates:
        lines.append(f"  {item['target']}  {item['service']} ({item['kind']})  {item['state']}")
    for item in result.get("upstream_unhealthy") or []:
        lines.append(f"  {item['target']}  {item['service']} (upstream) {item['state']}: "
                     "run by someone else; not restarted")
    if result.get("dry_run") and candidates:
        lines.append("dry run: nothing restarted; re-run with --confirm to start these")
    for item in result.get("restarted") or []:
        lines.append(f"  started {item['target']} {item['service']}: {item['state']}")
    if result.get("error"):
        lines.append(f"error: {result['error']} ({result.get('code')})")
    return "\n".join(lines)


def render(result: dict) -> str:
    storage = result.get("storage") or {}
    free = storage.get("free_bytes")
    lines = [f"free {'unknown' if free is None else f'{free / GB:.1f} GB'}, "
             f"floor {(storage.get('floor_bytes') or 0) / GB:.1f} GB"]
    if result.get("runtime_kind") == "native":
        return _render_native(result, lines)
    candidates = result.get("candidates") or []
    if not candidates:
        lines.append("no hosted service is stopped after exhausting its restarts")
    for item in candidates:
        lines.append(f"  {item['project']}  {item['container']}  exit {item['exit_code']}  "
                     f"restarts {item['restart_count']}/{item['max_retries']}")
    if result.get("dry_run") and candidates:
        lines.append("dry run: nothing restarted; re-run with --confirm to start these")
    for item in result.get("restarted") or []:
        lines.append(f"  started {item['container']}: {item['state']}")
    if result.get("error"):
        lines.append(f"error: {result['error']} ({result.get('code')})")
    return "\n".join(lines)
