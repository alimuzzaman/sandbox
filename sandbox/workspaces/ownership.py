"""Take back workspace files that a container wrote as another user."""
from __future__ import annotations

import json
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


def _in_use(folders: tuple[Path, ...], run: Callable[..., object]) -> bool:
    """Whether a container that still exists, running or not, mounts one of these folders,
    something in it or a folder above it, itself or through a named volume."""
    def ask(*argv):
        return run(["docker", *argv], capture_output=True, text=True, check=False, timeout=15)

    listed = ask("ps", "-a", "--no-trunc", "--format", "{{.Mounts}}")
    mounts = {mount for line in listed.stdout.splitlines() for mount in line.split(",") if mount}
    sources = {mount for mount in mounts if mount.startswith("/")}
    if listed.returncode == 0 and (volumes := sorted(mounts - sources)):
        listed = ask("volume", "inspect", "--format", "{{json .Options}}", *volumes)
        options = [json.loads(line) or {} for line in listed.stdout.splitlines() if line]
        sources |= {option["device"] for option in options if option.get("device", "").startswith("/")}
    if listed.returncode != 0:
        return True
    places = [Path(os.path.realpath(source)) for source in sources]
    return any(place.is_relative_to(folder) or folder.is_relative_to(place)
               for folder in map(Path, map(os.path.realpath, folders)) for place in places)


def reclaim_ownership(path: Path, *, workspace: Path | None = None,
                      run: Callable[..., object] = subprocess.run) -> bool:
    """Give entries below ``path`` that a container wrote as another user back to this one.

    Only such a container can: this process has no rights over them, and Sandbox
    never uses sudo. It sees nothing of the host but ``path``, so a symlink that
    leads elsewhere ends inside the container, and ``chown -h`` changes the link
    itself. It has no network and only the rights to read folders and to chown.
    Folders mounted below ``path`` are left out (needs Docker 25; an older one refuses).

    Files that a container still uses, such as the data of a stopped database,
    are not leftovers: while one mounts ``path`` or ``workspace``, where ``path``
    was before, or a folder above or in them, nothing is touched. The same holds when the engine's root is not
    the host's (rootless or remapped users): chown would give this user's own
    files away. False when there was nothing to do or it could not be done.
    """
    if any(mark in str(path) for mark in ',"\n') or path.is_symlink() or not _foreign_entry(path):
        return False
    try:
        from sandbox.core._docker import docker_daemon_preflight
        if docker_daemon_preflight().get("ok") is not True:
            return False
        engine = run(["docker", "info", "--format", "{{json .SecurityOptions}}"],
                     capture_output=True, text=True, check=False, timeout=15)
        if engine.returncode != 0 or "name=rootless" in engine.stdout or "name=userns" in engine.stdout:
            return False
        if _in_use((path, workspace or path), run):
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
             "--security-opt", "no-new-privileges",
             "--mount", f"type=bind,src={path},dst=/workspace,bind-recursive=disabled",
             "--entrypoint", "timeout", found.stdout.strip(), "-s", "KILL", str(OWNERSHIP_SECONDS),
             "find", "/workspace", "-xdev", "(", "!", "-user", str(uid), "-o", "!", "-group", str(gid), ")",
             "-exec", "chown", "-h", f"{uid}:{gid}", "{}", "+"],
            capture_output=True, text=True, check=False, timeout=OWNERSHIP_SECONDS + 15).returncode == 0
    except Exception:  # noqa: BLE001 -- the refusal this follows is the answer then
        return False
