"""Take back workspace files that a container wrote as another user."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Callable

# Images with ``find`` and ``timeout`` that a Sandbox host usually has. The first
# one present is used, none is pulled.
_OWNERSHIP_IMAGES = ("alpine:latest", "nginx:1.27-alpine", "redis:7.4-alpine", "caddy:2-alpine", "php:8.3-cli")
OWNERSHIP_SECONDS = 60


def _foreign_entry(path: Path) -> bool:
    """Whether something below ``path`` belongs to another user; symlinks are not followed."""
    pending = [str(path)]
    while pending:
        try:
            with os.scandir(pending.pop()) as entries:
                for entry in entries:
                    if entry.stat(follow_symlinks=False).st_uid != os.geteuid():
                        return True
                    if entry.is_dir(follow_symlinks=False):
                        pending.append(entry.path)
        except OSError:
            continue
    return False


def reclaim_ownership(path: Path, *, run: Callable[..., object] = subprocess.run) -> bool:
    """Give entries below ``path`` that a container wrote as another user back to this one.

    Only such a container can: this process has no rights over them, and Sandbox
    never uses sudo. It sees nothing of the host but ``path``, so a symlink that
    leads elsewhere ends inside the container, and ``chown -h`` changes the link
    itself. It has no network and only the rights to read folders and to chown.
    False when there was nothing to do or it could not be done.
    """
    if any(mark in str(path) for mark in ',"\n') or path.is_symlink() or not _foreign_entry(path):
        return False
    try:
        from sandbox.core._docker import docker_daemon_preflight
        if docker_daemon_preflight().get("ok") is not True:
            return False
        for name in _OWNERSHIP_IMAGES:
            found = run(["docker", "image", "inspect", "--format", "{{.Id}}", name],
                        capture_output=True, text=True, check=False, timeout=15)
            if found.returncode == 0:
                break
        else:
            return False
        uid, gid = os.geteuid(), os.getegid()
        return run(
            ["docker", "run", "--rm", "--init", "--pull", "never", "--network", "none", "--read-only",
             "--user", "0:0", "--cap-drop", "ALL", "--cap-add", "CHOWN", "--cap-add", "DAC_READ_SEARCH",
             "--security-opt", "no-new-privileges", "--mount", f"type=bind,src={path},dst=/workspace",
             "--entrypoint", "timeout", found.stdout.strip(), "-s", "KILL", str(OWNERSHIP_SECONDS),
             "find", "/workspace", "-xdev", "(", "!", "-user", str(uid), "-o", "!", "-group", str(gid), ")",
             "-exec", "chown", "-h", f"{uid}:{gid}", "{}", "+"],
            capture_output=True, text=True, check=False, timeout=OWNERSHIP_SECONDS + 15).returncode == 0
    except Exception:  # noqa: BLE001 -- the refusal this follows is the answer then
        return False
