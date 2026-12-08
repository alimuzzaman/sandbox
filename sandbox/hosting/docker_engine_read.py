"""Read-only owner-scoped Docker Engine Unix socket client.

Avoids repeated ``docker ps`` / ``docker inspect`` Go CLI subprocess spawns on
hot paths while preserving peer credential verification, strict label/field
whitelisting (never reading container ``Env`` or ``Mounts``), and bounded reads.
"""
from __future__ import annotations

import http.client
import json
import os
from pathlib import Path
import re
import socket
import stat
import struct
import sys
from urllib.parse import quote

ALLOWED_COMPOSE_LABELS = (
    "com.docker.compose.project",
    "com.docker.compose.project.config_files",
    "com.docker.compose.project.working_dir",
    "com.docker.compose.service",
    "com.docker.compose.container-number",
    "com.docker.compose.oneoff",
)

_FULL_ID = re.compile(r"[0-9a-f]{64}\Z")
_IDENT = re.compile(r"[0-9a-f]{12,64}\Z")
_MAX_CONTAINERS = 64


class DockerSocketError(RuntimeError):
    """Raised when the Docker Engine Unix socket is unavailable or invalid."""


class ContainerNotFoundError(DockerSocketError):
    """Raised when the engine reports HTTP 404 for a specific container id."""

    def __init__(self, container_id: str):
        super().__init__(f"no such container: {container_id}")
        self.container_id = container_id


def _docker_context(home: str) -> str | None:
    path = Path(home) / ".docker" / "config.json"
    try:
        with path.open("rb") as handle:
            raw = handle.read(65537)
    except FileNotFoundError:
        return ""
    except OSError:
        return None
    if len(raw) > 65536:
        return None
    try:
        cfg = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(cfg, dict):
        return None
    ctx = cfg.get("currentContext")
    if ctx is None:
        return ""
    return ctx if isinstance(ctx, str) else None


def resolve_owner_socket(owner, env: dict[str, str] | None) -> str | None:
    """Return an authorized local Docker Unix socket path, or ``None`` to use CLI."""
    if sys.platform != "linux" or not isinstance(env, dict):
        return None
    if "DOCKER_HOST" not in env and "XDG_RUNTIME_DIR" not in env:
        return None
    from sandbox.application.server_cli import ServerCliOwner
    if type(owner) is not ServerCliOwner:
        return None
    from sandbox.config.local_runtime import LocalRuntimeConfigError
    from sandbox.core._docker import local_runtime_selection
    try:
        if local_runtime_selection().remote_only:
            return None
    except LocalRuntimeConfigError:
        return None

    candidates: list[str] = []
    if "DOCKER_HOST" in env:
        docker_host = env["DOCKER_HOST"]
        if not isinstance(docker_host, str) or not docker_host.startswith("unix://"):
            return None
        candidates.append(docker_host[7:])
    else:
        ctx = _docker_context(owner.home)
        if ctx not in ("", "default", "rootless"):
            return None
        xdg = env.get("XDG_RUNTIME_DIR")
        if ctx == "rootless":
            if isinstance(xdg, str) and xdg:
                candidates.append(f"{xdg}/docker.sock")
        else:
            candidates.append("/var/run/docker.sock")
            if isinstance(xdg, str) and xdg:
                candidates.append(f"{xdg}/docker.sock")

    for candidate in candidates:
        if (not isinstance(candidate, str) or not os.path.isabs(candidate)
                or "\0" in candidate or ".." in candidate.split("/")):
            continue
        try:
            info = os.stat(candidate)
        except OSError:
            continue
        if stat.S_ISSOCK(info.st_mode) and os.access(candidate, os.R_OK | os.W_OK):
            return candidate
    return None


def _verify_peer_cred(sock, owner_uid: int) -> None:
    if not hasattr(socket, "SO_PEERCRED"):
        if sys.platform == "linux":
            raise DockerSocketError("docker socket peer credentials unavailable")
        return
    try:
        cred = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
    except OSError as exc:
        raise DockerSocketError("docker socket peer credentials unavailable") from exc
    if not isinstance(cred, (bytes, bytearray)) or len(cred) != 12:
        raise DockerSocketError("docker socket peer credentials malformed")
    pid, uid, _gid = struct.unpack("iII", cred)
    if pid <= 0 or uid not in (0, owner_uid):
        raise DockerSocketError("docker socket peer is not owned by this host authority")


class _UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, socket_path: str, owner_uid: int, *, timeout: float = 10):
        super().__init__("localhost", timeout=timeout)
        self._socket_path = socket_path
        self._owner_uid = owner_uid

    def connect(self):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.settimeout(self.timeout)
            sock.connect(self._socket_path)
            _verify_peer_cred(sock, self._owner_uid)
            self.sock = sock
        except BaseException:
            sock.close()
            raise


def _request_json(conn: http.client.HTTPConnection, path: str, *,
                  max_bytes: int = 1 << 20, missing_id: str | None = None):
    try:
        conn.request("GET", path, headers={"Host": "localhost", "Connection": "keep-alive"})
        resp = conn.getresponse()
        raw = resp.read(max_bytes + 1)
    except (OSError, http.client.HTTPException) as exc:
        raise DockerSocketError("docker socket request failed") from exc
    if len(raw) > max_bytes:
        raise DockerSocketError("docker socket response exceeded byte bound")
    if resp.status == 404 and missing_id is not None:
        raise ContainerNotFoundError(missing_id)
    if resp.status != 200:
        raise DockerSocketError(f"docker socket returned HTTP {resp.status}")
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise DockerSocketError("docker socket returned invalid JSON") from exc


def list_project_containers(socket_path: str, owner_uid: int, compose_project: str, *,
                            oneoff: str | None = None, timeout: float = 10) -> list[str]:
    """Return full 64-hex IDs of running containers in ``compose_project``."""
    labels = ["com.docker.compose.project=" + compose_project]
    if oneoff is not None:
        labels.append("com.docker.compose.oneoff=" + oneoff)
    filters = json.dumps({"label": labels}, separators=(",", ":"))
    path = f"/containers/json?filters={quote(filters, safe='')}"
    conn = _UnixHTTPConnection(socket_path, owner_uid, timeout=timeout)
    try:
        rows = _request_json(conn, path)
    finally:
        conn.close()
    if not isinstance(rows, list) or len(rows) > _MAX_CONTAINERS:
        raise DockerSocketError("docker socket container listing is invalid")
    ids: list[str] = []
    for row in rows:
        ident = row.get("Id") if isinstance(row, dict) else None
        if not isinstance(ident, str) or not _FULL_ID.fullmatch(ident):
            raise DockerSocketError("docker socket returned invalid container id")
        ids.append(ident)
    return ids


def inspect_containers(socket_path: str, owner_uid: int, container_ids, *,
                       timeout: float = 10) -> list[dict]:
    """Return bounded nonsecret projection dicts for ``container_ids`` over one connection."""
    idents = list(container_ids)
    if (not idents or len(idents) > _MAX_CONTAINERS
            or any(not isinstance(ident, str) or not _IDENT.fullmatch(ident) for ident in idents)):
        raise DockerSocketError("container id list is invalid")
    conn = _UnixHTTPConnection(socket_path, owner_uid, timeout=timeout)
    results: list[dict] = []
    try:
        for ident in idents:
            payload = _request_json(conn, f"/containers/{ident}/json", missing_id=ident)
            if not isinstance(payload, dict):
                raise DockerSocketError("docker socket inspect payload is invalid")
            full_id = payload.get("Id")
            if not isinstance(full_id, str) or not _FULL_ID.fullmatch(full_id) or not full_id.startswith(ident):
                raise DockerSocketError("docker socket inspect returned invalid container id")
            state = payload.get("State")
            config = payload.get("Config")
            if not isinstance(state, dict) or not isinstance(config, dict):
                raise DockerSocketError("docker socket inspect payload missing State/Config")
            cmd = config.get("Cmd")
            if cmd is not None and (not isinstance(cmd, list) or not all(isinstance(item, str) for item in cmd)):
                raise DockerSocketError("docker socket inspect payload has invalid Cmd")
            raw_labels = config.get("Labels")
            if raw_labels is None:
                raw_labels = {}
            elif not isinstance(raw_labels, dict):
                raise DockerSocketError("docker socket inspect payload has invalid Labels")
            projected_labels: dict[str, str | None] = {}
            for key in ALLOWED_COMPOSE_LABELS:
                value = raw_labels.get(key)
                if value is not None and not isinstance(value, str):
                    raise DockerSocketError("docker socket inspect payload has invalid label value")
                projected_labels[key] = value
            results.append({
                "id": full_id,
                "running": state.get("Running") is True,
                "cmd": cmd,
                "labels": projected_labels,
            })
    finally:
        conn.close()
    return results
