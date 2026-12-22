"""Host-local evidence for the keep-set routine (spec 090).

Every collector is bounded and reports whether its answer is complete; the
policy treats an incomplete answer as "keep". External commands go through an
injectable ``run(argv, timeout) -> (code, stdout, stderr)`` so tests never
reach a real engine, and every engine call sits behind
:func:`sandbox.core._docker.local_runtime_remote_only`.

Facts from xspeed-dev that shaped this module (2026-12-03):

* deploy-src checkouts have no Git remote. Sandbox pushes a commit to a local
  branch (``master`` or the immutable ``sandbox-source-<sha>``) and resets a
  detached ``HEAD`` to it, so "pushed" means "HEAD is the commit Sandbox
  materialized", never a remote-tracking ref.
* Docker 29 uses the containerd image store: images and build cache live in
  ``/var/lib/containerd``; ``/var/lib/docker`` holds volumes and logs.
* Large co-tenant trees (``/srv/miu-data``, ``/home/miu``, ``/opt/miu``) sit
  outside the Sandbox user and need ``sudo -n`` to be measured.
* A live process can hold a deleted working directory
  (``/proc/<pid>/cwd -> /path (deleted)``).
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import time
from typing import Any

from sandbox.workspaces.staged_source import start_in_progress

from .policy import parse_size, KeepSetPolicyError

Runner = Callable[[list, float], tuple]

DOCKER_TIMEOUT = 60.0
DOCKER_DF_TIMEOUT = 180.0
GIT_TIMEOUT = 15.0
DU_TIMEOUT = 120.0
INSPECT_CHUNK = 100
TMP_WALK_LIMIT = 20000
PINS_FILE = "pins.json"
_PIN_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:@/+=-]{0,255}$")
_DELETED = " (deleted)"
_SOURCE_BRANCH = re.compile(r"^refs/heads/sandbox-source-(?P<sha>[0-9a-f]{40})$")
_SHA = re.compile(r"^[0-9a-f]{40}$")
_IMAGE_LINE = re.compile(r"^\s*image:\s*[\"']?(?P<ref>[^\s\"'#]+)")
_AGO = re.compile(
    r"^(?:(?P<n>\d+)|an?|about an?|less than an?)\s+(?P<unit>second|minute|hour|day|week|month|year)s?\s+ago$",
    re.IGNORECASE,
)
_AGO_UNITS = {"second": 1, "minute": 60, "hour": 3600, "day": 86400,
              "week": 604800, "month": 2592000, "year": 31536000}
_GIT_SAFE = ("-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null",
             "-c", "core.untrackedCache=false", "--no-optional-locks")


def default_run(argv: list, timeout: float) -> tuple[int, str, str]:
    """Run one bounded command; 124 means it timed out, 127 not found."""
    argv, limit = [str(item) for item in argv], timeout
    tool = shutil.which("timeout") if argv[:2] == ["sudo", "-n"] else None
    if tool:
        # This process cannot signal a root child: ``subprocess.run`` would wait
        # for it to finish. Only a bound inside sudo stops it; ours comes later.
        argv[2:2] = [tool, "-k", "1", str(max(int(timeout), 1))]
        limit = timeout + 3
    try:
        done = subprocess.run(
            argv, capture_output=True, text=True,
            timeout=limit, check=False, start_new_session=True,
            env={**_minimal_env(), "GIT_OPTIONAL_LOCKS": "0", "LC_ALL": "C"},
        )
    except subprocess.TimeoutExpired:
        return 124, "", "timed out"
    except (FileNotFoundError, PermissionError):
        return 127, "", "not found"
    except OSError as exc:
        return 126, "", type(exc).__name__
    return done.returncode, done.stdout or "", done.stderr or ""


def _minimal_env() -> dict[str, str]:
    keep = ("PATH", "HOME", "USER", "LOGNAME", "SANDBOX_HOME", "DOCKER_HOST",
            "DOCKER_CONTEXT", "DOCKER_CONFIG", "XDG_RUNTIME_DIR")
    return {key: os.environ[key] for key in keep if key in os.environ}


def _epoch(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str) or not value:
        return None
    text = value.strip()
    # Docker prints nanoseconds and sometimes a zone name after the offset.
    text = re.sub(r"(\.\d{6})\d+", r"\1", text)
    text = re.sub(r"\s+[A-Z]{2,5}$", "", text)
    text = text.replace("Z", "+00:00")
    for candidate in (text, text.replace(" ", "T", 1)):
        try:
            moment = datetime.fromisoformat(candidate)
        except ValueError:
            continue
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return moment.timestamp()
    match = re.fullmatch(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\s*([+-]\d{4})", text)
    if match:
        try:
            return datetime.strptime(" ".join(match.groups()), "%Y-%m-%d %H:%M:%S %z").timestamp()
        except ValueError:
            return None
    return None


def _ago(value: Any, now: float) -> float | None:
    if not isinstance(value, str):
        return None
    match = _AGO.fullmatch(value.strip())
    if match is None:
        return None
    amount = int(match.group("n") or 1)
    return now - amount * _AGO_UNITS[match.group("unit").lower()]


def _size(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if not isinstance(value, str):
        return None
    text = value.split("(", 1)[0].strip()
    try:
        return parse_size(text)
    except KeepSetPolicyError:
        return None


def _json_lines(text: str) -> list:
    rows = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except ValueError:
            return []
    return rows


# --------------------------------------------------------------------------
# Docker
# --------------------------------------------------------------------------

def _remote_only() -> bool:
    try:
        from sandbox.core._docker import local_runtime_remote_only
        return bool(local_runtime_remote_only())
    except Exception:
        return True


def _inspect(run: Runner, noun: list, ids: list[str]) -> list | None:
    rows: list = []
    for start in range(0, len(ids), INSPECT_CHUNK):
        chunk = ids[start:start + INSPECT_CHUNK]
        code, out, _err = run(["docker", *noun, "inspect", *chunk], DOCKER_TIMEOUT)
        if code != 0:
            # An object removed between list and inspect makes the whole call
            # fail; inspect one by one and drop only the vanished ones.
            for single in chunk:
                code, out, err = run(["docker", *noun, "inspect", single], DOCKER_TIMEOUT)
                if code == 0:
                    try:
                        rows.extend(json.loads(out or "[]"))
                    except ValueError:
                        return None
                elif "no such" not in str(err).lower():
                    return None
            continue
        try:
            parsed = json.loads(out or "[]")
        except ValueError:
            return None
        if not isinstance(parsed, list):
            return None
        rows.extend(parsed)
    return rows


def _ids(run: Runner, argv: list) -> list[str] | None:
    code, out, _err = run(argv, DOCKER_TIMEOUT)
    if code != 0:
        return None
    return list(dict.fromkeys(line.strip() for line in out.splitlines() if line.strip()))


def _container_row(raw: Mapping) -> dict:
    config = raw.get("Config") or {}
    state = raw.get("State") or {}
    return {
        "id": str(raw.get("Id") or ""),
        "name": str(raw.get("Name") or "").lstrip("/"),
        "running": bool(state.get("Running")),
        "status": str(state.get("Status") or ""),
        "labels": dict(config.get("Labels") or {}),
        "image_id": str(raw.get("Image") or ""),
        "image_ref": str(config.get("Image") or ""),
        "mounts": [
            {"type": str(mount.get("Type") or ""), "name": str(mount.get("Name") or ""),
             "source": str(mount.get("Source") or "")}
            for mount in raw.get("Mounts") or () if isinstance(mount, Mapping)
        ],
    }


def docker_objects(run: Runner = default_run, *, now: float | None = None,
                   remote_only: bool | None = None, measure: bool = True) -> dict:
    """Containers (incl. stopped), volumes, images and build cache.

    ``complete`` is true only when every listing and inspection succeeded.
    Sizes are optional (``docker system df``): their absence never makes the
    evidence incomplete, it only leaves items unmeasured.
    """
    now = time.time() if now is None else now
    if remote_only if remote_only is not None else _remote_only():
        return {"complete": False, "reason": "local_runtime_remote_only"}
    container_ids = _ids(run, ["docker", "ps", "-aq", "--no-trunc"])
    volume_names = _ids(run, ["docker", "volume", "ls", "-q"])
    image_ids = _ids(run, ["docker", "image", "ls", "-aq", "--no-trunc"])
    if container_ids is None or volume_names is None or image_ids is None:
        return {"complete": False, "reason": "container_engine_unavailable"}
    containers = _inspect(run, ["container"], container_ids) if container_ids else []
    volumes = _inspect(run, ["volume"], volume_names) if volume_names else []
    images = _inspect(run, ["image"], image_ids) if image_ids else []
    if containers is None or volumes is None or images is None:
        return {"complete": False, "reason": "container_engine_unavailable"}
    result: dict[str, Any] = {
        "complete": True,
        "containers": [_container_row(item) for item in containers if isinstance(item, Mapping)],
        "volumes": [
            {"name": str(item.get("Name") or ""), "labels": dict(item.get("Labels") or {}),
             "created_at": _epoch(item.get("CreatedAt")),
             "mountpoint": str(item.get("Mountpoint") or ""), "size_bytes": None}
            for item in volumes if isinstance(item, Mapping)
        ],
        "images": [],
        "totals": {},
        "build_cache": {"complete": False, "records": [], "total_bytes": None},
    }
    seen: set[str] = set()
    for item in images:
        if not isinstance(item, Mapping):
            continue
        image_id = str(item.get("Id") or "")
        if not image_id or image_id in seen:
            continue
        seen.add(image_id)
        size = item.get("Size")
        result["images"].append({
            "id": image_id,
            "repo_tags": [str(tag) for tag in item.get("RepoTags") or () if tag],
            "created": _epoch(item.get("Created")),
            "labels": dict(((item.get("Config") or {}).get("Labels")) or {}),
            "size_bytes": size if isinstance(size, int) and not isinstance(size, bool) else None,
        })
    if measure:
        _attach_sizes(run, result, now)
        _attach_volume_mtimes(run, result)
    return result


def _attach_volume_mtimes(run: Runner, result: dict) -> None:
    """Last write to each volume's data directory, when ``sudo -n`` allows.

    A volume created long ago may have lost its container an hour ago; its
    data directory says so. Without privilege the creation time is used.
    """
    code, out, _err = run(["sudo", "-n", "find", "/var/lib/docker/volumes", "-mindepth", "2",
                           "-maxdepth", "2", "-name", "_data", "-printf", "%T@ %h\n"], 120)
    if code != 0:
        result["volume_mtimes"] = "unavailable"
        return
    stamps: dict[str, float] = {}
    for line in out.splitlines():
        stamp, _, directory = line.partition(" ")
        try:
            stamps[os.path.basename(directory.rstrip("/"))] = float(stamp)
        except ValueError:
            continue
    for volume in result["volumes"]:
        if volume["name"] in stamps:
            volume["data_mtime"] = stamps[volume["name"]]
    result["volume_mtimes"] = "measured"


def _attach_sizes(run: Runner, result: dict, now: float) -> None:
    code, out, _err = run(["docker", "system", "df", "--format", "{{json .}}"], DOCKER_DF_TIMEOUT)
    if code == 0:
        for row in _json_lines(out):
            if not isinstance(row, Mapping):
                continue
            kind = str(row.get("Type") or "").lower()
            key = ("images" if kind.startswith("image") else "containers" if kind.startswith("container")
                   else "volumes" if "volume" in kind else "build_cache" if "cache" in kind else None)
            if key:
                result["totals"][key] = _size(row.get("Size"))
    total = result["totals"].get("build_cache")
    if isinstance(total, int):
        result["build_cache"].update({"total_bytes": total, "complete": True,
                                      "records_complete": False})
    code, out, _err = run(["docker", "system", "df", "-v", "--format", "{{json .}}"], DOCKER_DF_TIMEOUT)
    if code != 0:
        return
    try:
        verbose = json.loads(out.strip().splitlines()[-1]) if out.strip() else None
    except (ValueError, IndexError):
        verbose = None
    if not isinstance(verbose, Mapping):
        return
    unique = {f"{row.get('Repository')}:{row.get('Tag')}": _size(row.get("UniqueSize"))
              for row in verbose.get("Images") or () if isinstance(row, Mapping)}
    for image in result["images"]:
        values = [unique.get(tag) for tag in image["repo_tags"]]
        if values and all(isinstance(value, int) for value in values):
            # What removing every tag of this image frees: layers shared with
            # other images stay (xspeed-dev: 34.6 GB listed, 1.3 GB unique).
            image["unique_bytes"] = max(values)
    sizes = {str(row.get("Name") or ""): _size(row.get("Size"))
             for row in verbose.get("Volumes") or () if isinstance(row, Mapping)}
    for volume in result["volumes"]:
        if sizes.get(volume["name"]) is not None:
            volume["size_bytes"] = sizes[volume["name"]]
    records = []
    for row in verbose.get("BuildCache") or ():
        if not isinstance(row, Mapping):
            continue
        last = _epoch(row.get("LastUsedAt")) or _ago(row.get("LastUsedSince"), now)
        records.append({
            "id": str(row.get("ID") or ""), "size_bytes": _size(row.get("Size")) or 0,
            "in_use": str(row.get("InUse")).lower() == "true",
            "shared": str(row.get("Shared")).lower() == "true",
            "last_used": last, "type": str(row.get("CacheType") or ""),
        })
    if records or verbose.get("BuildCache") == []:
        result["build_cache"].update({"records": records, "records_complete": True, "complete": True})
        if result["build_cache"].get("total_bytes") is None:
            result["build_cache"]["total_bytes"] = sum(item["size_bytes"] for item in records)


def volume_state(run: Runner, name: str, *, data_mtime: bool = True) -> dict | None:
    """Fresh state of one volume for revalidation; raises on engine loss.

    ``data_mtime=False`` skips the privileged data-directory ``stat``.
    """
    code, out, err = run(["docker", "volume", "inspect", name], DOCKER_TIMEOUT)
    if code != 0:
        if "no such volume" in str(err).lower():
            return None
        raise OSError("container_engine_unavailable")
    rows = json.loads(out or "[]")
    item = rows[0] if isinstance(rows, list) and rows else {}
    users = _ids(run, ["docker", "ps", "-aq", "--no-trunc", "--filter", f"volume={name}"])
    if users is None:
        raise OSError("container_engine_unavailable")
    measure, data_mtime = data_mtime, None
    code, out = 1, ""
    if measure and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,254}", name):
        code, out, _err = run(["sudo", "-n", "stat", "-c", "%Y",
                               f"/var/lib/docker/volumes/{name}/_data"], 30)
    if code == 0:
        try:
            data_mtime = float(out.strip())
        except ValueError:
            data_mtime = None
    return {"name": item.get("Name"), "labels": dict(item.get("Labels") or {}),
            "created_at": _epoch(item.get("CreatedAt")), "users": users,
            # As the engine printed it, for the host probe to compare again.
            "created_at_raw": item.get("CreatedAt") if isinstance(item.get("CreatedAt"), str) else None,
            "mountpoint": str(item.get("Mountpoint") or ""), "data_mtime": data_mtime}


def image_state(run: Runner, locator: str) -> dict | None:
    code, out, err = run(["docker", "image", "inspect", locator], DOCKER_TIMEOUT)
    if code != 0:
        if "no such image" in str(err).lower() or "not found" in str(err).lower():
            return None
        raise OSError("container_engine_unavailable")
    rows = json.loads(out or "[]")
    item = rows[0] if isinstance(rows, list) and rows else {}
    image_id = str(item.get("Id") or "")
    users = _ids(run, ["docker", "ps", "-aq", "--no-trunc", "--filter", f"ancestor={image_id}"])
    if users is None:
        raise OSError("container_engine_unavailable")
    return {"id": image_id, "created": _epoch(item.get("Created")),
            "repo_tags": list(item.get("RepoTags") or ()), "users": users}


def build_cache_total(run: Runner) -> int | None:
    code, out, _err = run(["docker", "system", "df", "--format", "{{json .}}"], DOCKER_DF_TIMEOUT)
    if code != 0:
        raise OSError("container_engine_unavailable")
    for row in _json_lines(out):
        if isinstance(row, Mapping) and "cache" in str(row.get("Type") or "").lower():
            return _size(row.get("Size"))
    return None


# --------------------------------------------------------------------------
# Git state of one checkout
# --------------------------------------------------------------------------

def git_state(path: str | Path, run: Runner = default_run) -> tuple[str, str]:
    """``(state, detail)``; state is clean, uncommitted, unpushed or unverifiable.

    Clean means ``HEAD`` is the commit Sandbox materialized and no tracked
    file is modified. The materialized commit is the tip of a local branch
    that only receive-pack writes: an immutable ``sandbox-source-<sha>`` whose
    name matches its commit, or a branch whose newest reflog entry is a push.
    A commit on top of it (``HEAD`` at no such tip) is unpushed work.

    A repository that only got the pushes of job starts has no commit checked
    out: it is clean when nothing else is in it. While a start that pushed to
    it has not finished, its state is ``unverifiable``.
    """
    root = Path(path)
    try:
        marker = root / ".git"
        if marker.is_symlink() or not (marker.is_dir() or marker.is_file()):
            return "unverifiable", "no_git_metadata"
    except OSError:
        return "unverifiable", "git_metadata_unreadable"
    git = ["git", *_GIT_SAFE, "-C", str(root)]
    code, out, _err = run([*git, "for-each-ref", "--format=%(refname)", "refs"], GIT_TIMEOUT)
    refs = out.split() if code == 0 else []
    if any(map(start_in_progress, refs)):
        return "unverifiable", "job_start_in_progress"
    code, out, _err = run([*git, "rev-parse", "--verify", "-q", "HEAD"], GIT_TIMEOUT)
    head = out.strip().lower()
    if code != 0 or not _SHA.fullmatch(head):
        if (refs and all(ref.startswith("refs/sandbox/") for ref in refs)
                and not (root / ".git" / "logs" / "HEAD").exists()
                and run([*git, "symbolic-ref", "-q", "HEAD"], GIT_TIMEOUT)[0] == 0
                and run([*git, "status", "--porcelain"], GIT_TIMEOUT)[:2] == (0, "")):
            return "clean", "push_base_only"
        return "unverifiable", "head_unreadable"
    code, out, _err = run([*git, "for-each-ref", "--format=%(objectname) %(refname)", "refs/heads"],
                          GIT_TIMEOUT)
    if code != 0:
        return "unverifiable", "refs_unreadable"
    tips: dict[str, list[str]] = {}
    for line in out.splitlines():
        sha, _, ref = line.strip().partition(" ")
        if _SHA.fullmatch(sha) and ref:
            tips.setdefault(sha, []).append(ref)
    code, out, _err = run([*git, "symbolic-ref", "-q", "HEAD"], GIT_TIMEOUT)
    symbolic = out.strip() if code == 0 else None
    if code not in (0, 1):
        return "unverifiable", "head_unreadable"
    materialized = False
    for ref in tips.get(head, ()):
        source = _SOURCE_BRANCH.fullmatch(ref)
        if source and source.group("sha") == head:
            materialized = True
            break
        if symbolic is None or ref == symbolic:
            # Detached HEAD at a branch tip: a local commit would have left
            # HEAD at no tip at all. A checked-out branch moves on commit,
            # so its own reflog must say the tip came from a push.
            code, log, _err = run([*git, "reflog", "show", "-n", "1", "--format=%gs", ref],
                                  GIT_TIMEOUT)
            subject = log.strip().lower()
            if code == 0 and subject.startswith("push"):
                materialized = True
                break
            if code == 0 and symbolic is None and not subject:
                # No reflog for the tip: still only receive-pack writes
                # branches in a detached materialization.
                materialized = True
                break
            if code != 0 or not subject:
                return "unverifiable", "reflog_unreadable"
    if not materialized:
        if tips:
            return "unpushed", ("head_beyond_materialized_commit" if symbolic is None
                                else "branch_moved_locally")
        return "unverifiable", "materialized_commit_unknown"
    code, _out, _err = run([*git, "rev-parse", "-q", "--verify", "refs/stash"], GIT_TIMEOUT)
    if code == 0:
        return "unpushed", "stash_present"
    if code != 1:
        return "unverifiable", "stash_unreadable"
    code, out, _err = run([*git, "reflog", "show", "-n", "200", "--format=%gs", "HEAD"], GIT_TIMEOUT)
    if code != 0:
        return "unverifiable", "reflog_unreadable"
    if any(line.strip().lower().startswith(("commit", "merge", "cherry-pick", "rebase", "revert"))
           for line in out.splitlines()):
        # A commit made here and then moved away from is still local work.
        return "unpushed", "local_commits_in_reflog"
    # Untracked files count: a new source file or a patch nobody added is work
    # too (ignored files are not listed).
    code, out, _err = run([*git, "status", "--porcelain", "--untracked-files=normal"], GIT_TIMEOUT)
    if code != 0:
        return "unverifiable", "status_unreadable"
    lines = [line for line in out.splitlines() if line.strip()]
    if any(not line.startswith("??") for line in lines):
        return "uncommitted", "tracked_files_modified"
    if lines:
        return "uncommitted", "untracked_files"
    return "clean", "materialized_commit"


def activity_mtime(path: str | Path) -> float | None:
    """Newest mtime of an entry and its immediate children, ignoring ``.git``.

    The probe's own measure includes ``.git``, which any ``git status`` without
    ``--no-optional-locks`` rewrites (xspeed-dev, 2026-12-03: one read-only
    survey made 1,240 idle checkouts look recent). Git metadata is not work,
    except the refs that only a job start writes.
    """
    root = Path(path)
    try:
        newest = max((entry.stat().st_mtime for entry in root.glob(".git/refs/sandbox/*")), default=None)
        with os.scandir(root) as children:
            for child in children:
                if child.name == ".git":
                    continue
                try:
                    stamp = child.stat(follow_symlinks=False).st_mtime
                except OSError:
                    continue
                newest = stamp if newest is None or stamp > newest else newest
    except OSError:
        return None
    if newest is None:
        try:
            return root.lstat().st_mtime
        except OSError:
            return None
    return newest


# --------------------------------------------------------------------------
# processes, /tmp, pins
# --------------------------------------------------------------------------

def _clean_link(target: str) -> str | None:
    if target.endswith(_DELETED):
        target = target[: -len(_DELETED)]
    if not target.startswith("/"):
        return None  # socket:[..], pipe:[..], anon_inode:..
    return os.path.normpath(target)


PROCESS_SCAN_TIMEOUT = 60.0


def privileged_process_scan(run: Runner, proc_root: str | Path = "/proc", *,
                            timeout: float = PROCESS_SCAN_TIMEOUT) -> tuple[list[str] | None, bool]:
    """Working dirs and open files of every user's processes, through ``sudo -n``.

    Read-only (``find -printf %l`` of ``<pid>/cwd`` and ``<pid>/fd/*``).
    Returns ``(targets, ok)``: ``(None, True)`` when ``sudo -n`` is not
    allowed (only this uid's processes can be read), ``(None, False)`` when it
    is allowed but the listing failed or timed out. A process that exits
    during the walk only makes ``find`` exit 1 with the rest listed.
    """
    code, _out, _err = run(["sudo", "-n", "true"], min(10.0, max(timeout, 1.0)))
    if code != 0:
        return None, True
    root = os.path.normpath(str(proc_root))
    code, out, _err = run(["sudo", "-n", "find", root, "-mindepth", "2", "-maxdepth", "3",
                           "(", "-path", f"{root}/[0-9]*/cwd", "-o", "-path", f"{root}/[0-9]*/fd/*", ")",
                           "-printf", "%l\\0"], max(timeout, 1.0))
    if code not in (0, 1) or (code == 1 and not out):
        return None, False
    return [item for item in out.split("\0") if item], True


def privileged_process_targets(run: Runner, proc_root: str | Path = "/proc") -> list[str] | None:
    """:func:`privileged_process_scan`'s targets; None when unavailable or failed."""
    return privileged_process_scan(run, proc_root)[0]


def process_paths(proc_root: str | Path = "/proc", *, uid: int | None = None,
                  run: Runner | None = None,
                  timeout: float = PROCESS_SCAN_TIMEOUT) -> tuple[frozenset, bool, str | None]:
    """Paths (and every ancestor) of process working dirs and open files.

    Returns ``(busy_paths, complete, reason)``. With ``run``, every user's
    processes are read through ``sudo -n`` first (another account, such as a
    co-tenant's agent, may hold a Sandbox path); without it, or when that is
    not allowed, only this uid's processes are read and a process of another
    user is skipped. A process that exits is skipped; an unlistable ``/proc``,
    or an allowed ``sudo -n`` scan that failed or ran out of ``timeout``, is
    incomplete.
    """
    uid = os.getuid() if uid is None else uid
    root = Path(proc_root)
    try:
        pids = [entry for entry in os.listdir(root) if entry.isdigit()]
    except OSError:
        return frozenset(), False, "process_table_unreadable"
    busy: set[str] = set()

    def add(target: str | None) -> None:
        if not target:
            return
        current = target
        while current and current not in busy:
            busy.add(current)
            parent = os.path.dirname(current)
            if parent == current:
                break
            current = parent

    for pid in pids:
        base = root / pid
        try:
            if os.stat(base).st_uid != uid:
                continue
        except OSError:
            continue
        try:
            add(_clean_link(os.readlink(base / "cwd")))
        except OSError:
            pass
        try:
            descriptors = os.listdir(base / "fd")
        except OSError:
            continue
        for fd in descriptors:
            try:
                add(_clean_link(os.readlink(base / "fd" / fd)))
            except OSError:
                continue
    if run is not None:
        targets, scanned = privileged_process_scan(run, root, timeout=timeout)
        if not scanned:
            return frozenset(busy), False, "privileged_process_scan_failed"
        for target in targets or ():
            add(_clean_link(target))
    # Bound Unix sockets (any user's): a listener in /tmp is in use even when
    # no process of ours holds it open.
    try:
        with open(root / "net" / "unix", encoding="utf-8", errors="replace") as handle:
            next(handle, None)
            for line in handle:
                fields = line.split(None, 7)
                if len(fields) == 8 and fields[7].startswith("/"):
                    add(_clean_link(fields[7].rstrip("\n")))
    except OSError:
        pass
    busy.discard("/")
    return frozenset(busy), True, None


def _walk_newest(path: Path, *, limit: int, deadline: float) -> tuple[float | None, int | None, bool]:
    """Newest mtime and allocated size of a tree; bounded, never follows links."""
    try:
        top = path.lstat()
    except OSError:
        return None, None, False
    newest = top.st_mtime
    size = getattr(top, "st_blocks", 0) * 512
    if not stat.S_ISDIR(top.st_mode):
        return newest, size, True
    seen = 0
    stack = [path]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    seen += 1
                    if seen > limit or time.monotonic() > deadline:
                        return newest, None, False
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except OSError:
                        return newest, None, False
                    newest = max(newest, info.st_mtime)
                    size += getattr(info, "st_blocks", 0) * 512
                    if stat.S_ISDIR(info.st_mode):
                        stack.append(Path(entry.path))
        except OSError:
            return newest, None, False
    return newest, size, True


def tmp_items(tmp_root: str | Path = "/tmp", *, uid: int | None = None,
              budget_seconds: float = 60.0) -> dict:
    """Direct children of ``/tmp`` owned by this user, with activity and size."""
    uid = os.getuid() if uid is None else uid
    root = Path(tmp_root)
    deadline = time.monotonic() + budget_seconds
    try:
        children = sorted(os.listdir(root))
    except OSError:
        return {"complete": False, "reason": "tmp_unreadable", "items": []}
    items = []
    for name in children:
        path = root / name
        try:
            info = path.lstat()
        except OSError:
            continue
        if info.st_uid != uid:
            continue
        link = stat.S_ISLNK(info.st_mode)
        special = not (link or stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode))
        newest, size, complete = ((info.st_mtime, None, True) if link or special
                                  else _walk_newest(path, limit=TMP_WALK_LIMIT, deadline=deadline))
        items.append({
            "name": name, "path": str(path), "uid": info.st_uid, "inode": info.st_ino,
            "device": info.st_dev,
            "symlink": link, "special": special, "newest_mtime": newest,
            "size_bytes": size, "walk_complete": complete,
        })
    return {"complete": True, "items": items}


def tmp_item_state(path: str | Path, *, deadline: float) -> dict | None:
    target = Path(path)
    try:
        info = target.lstat()
    except FileNotFoundError:
        return None
    newest, _size, complete = (_walk_newest(target, limit=TMP_WALK_LIMIT, deadline=deadline)
                               if stat.S_ISDIR(info.st_mode) else (info.st_mtime, None, True))
    return {"uid": info.st_uid, "inode": info.st_ino, "device": info.st_dev,
            "symlink": stat.S_ISLNK(info.st_mode),
            "is_dir": stat.S_ISDIR(info.st_mode), "regular": stat.S_ISREG(info.st_mode),
            "newest_mtime": newest, "walk_complete": complete,
            "parent": str(target.parent)}


# --------------------------------------------------------------------------
# hosted deployment sources (deploy-src/hosts/<project>)
# --------------------------------------------------------------------------

HOSTED_SOURCE_WALK_LIMIT = 200000


def hosted_sources_root(sandbox_home: Path) -> Path | None:
    """``<home>/deploy-src/hosts`` when no part below the home is a symlink.

    None when ``deploy-src`` or ``hosts`` is a symlink, is not a directory,
    or resolves anywhere but directly under the resolved home: following one
    would list (and later remove) another tree. A missing directory is fine.
    """
    home = Path(sandbox_home)
    root = home / "deploy-src" / "hosts"
    for part in (home / "deploy-src", root):
        try:
            info = part.lstat()
        except FileNotFoundError:
            return root
        except OSError:
            return None
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            return None
    try:
        if Path(os.path.realpath(root)) != Path(os.path.realpath(home)) / "deploy-src" / "hosts":
            return None
    except OSError:
        return None
    return root


def hosted_source_path_safe(sandbox_home: Path, path: str | Path) -> str | None:
    """None when ``path`` is a real directory directly under a safe hosts root, else why not."""
    root = hosted_sources_root(sandbox_home)
    if root is None:
        return "unsafe_path"
    target = Path(path)
    if os.path.normpath(str(target.parent)) != os.path.normpath(str(root)):
        return "not_direct_hosts_child"
    try:
        info = target.lstat()
    except FileNotFoundError:
        return "already_absent"
    except OSError:
        return "unsafe_path"
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        return "unsafe_path"
    canonical_root = os.path.realpath(root)
    canonical = os.path.realpath(target)
    if os.path.dirname(canonical) != canonical_root or os.path.basename(canonical) != target.name:
        return "unsafe_path"
    return None


def mount_targets(run: Runner, *, timeout: float = 30.0) -> list[str] | None:
    """Every mount point on the host, normalised; None when the table is unreadable.

    The same mount-table read ``host destroy`` makes before removing a source
    (``findmnt -rn --raw -o TARGET``).
    """
    code, out, _err = run(["findmnt", "-rn", "--raw", "-o", "TARGET"], timeout)
    if code != 0:
        return None
    targets = []
    for line in str(out or "").splitlines():
        mount = line.strip()
        if not mount:
            continue
        # findmnt --raw escapes blanks and backslashes as \xNN.
        mount = re.sub(r"\\x([0-9a-fA-F]{2})", lambda match: chr(int(match.group(1), 16)), mount)
        targets.append(os.path.normpath(mount))
    # A host always has its root mounted: an empty table was not read.
    return targets or None


def mounted_within(run: Runner, path: str | Path, *, timeout: float = 30.0,
                   mounts: list[str] | None = None) -> bool | None:
    """Whether ``path`` (or its canonical form) or anything below it is a mount point.

    None when the mount table is unreadable, so a bind or volume mounted
    inside the tree is never descended into. ``mounts`` reuses a table
    already read by :func:`mount_targets`.
    """
    if mounts is None:
        mounts = mount_targets(run, timeout=timeout)
        if mounts is None:
            return None
    targets = {os.path.normpath(str(path))}
    try:
        targets.add(os.path.realpath(str(path)))
    except OSError:
        pass
    for mount in mounts:
        for target in targets:
            if mount == target or mount.startswith(target.rstrip("/") + "/"):
                return True
    return False


def hosted_sources(sandbox_home: Path, *, budget_seconds: float = 120.0) -> dict:
    """Direct children of ``deploy-src/hosts`` with their newest activity and size.

    Incomplete when ``deploy-src`` or ``hosts`` is a symlink or escapes the
    home (:func:`hosted_sources_root`), so nothing there is ever selected.
    """
    root = hosted_sources_root(sandbox_home)
    if root is None:
        return {"complete": False, "reason": "hosted_sources_unsafe_path", "items": []}
    deadline = time.monotonic() + budget_seconds
    try:
        names = sorted(os.listdir(root))
    except FileNotFoundError:
        return {"complete": True, "items": []}
    except OSError:
        return {"complete": False, "reason": "hosted_sources_unreadable", "items": []}
    items = []
    for name in names:
        path = root / name
        try:
            info = path.lstat()
        except OSError:
            continue
        link = stat.S_ISLNK(info.st_mode)
        directory = stat.S_ISDIR(info.st_mode)
        newest, size, complete = ((info.st_mtime, None, True) if link or not directory
                                  else _walk_newest(path, limit=HOSTED_SOURCE_WALK_LIMIT, deadline=deadline))
        items.append({"name": name, "path": str(path), "uid": info.st_uid, "inode": info.st_ino,
                      "symlink": link, "is_dir": directory, "newest_mtime": newest,
                      "size_bytes": size, "walk_complete": complete})
    return {"complete": True, "items": items}


def hosted_source_state(path: str | Path, *, deadline: float) -> dict | None:
    target = Path(path)
    try:
        info = target.lstat()
    except FileNotFoundError:
        return None
    directory = stat.S_ISDIR(info.st_mode)
    newest, _size, complete = (_walk_newest(target, limit=HOSTED_SOURCE_WALK_LIMIT, deadline=deadline)
                               if directory else (info.st_mtime, None, True))
    return {"uid": info.st_uid, "inode": info.st_ino, "symlink": stat.S_ISLNK(info.st_mode),
            "is_dir": directory, "newest_mtime": newest, "walk_complete": complete}


def hosted_references(sandbox_home: Path) -> dict:
    """What still refers to each hosted project on this host, from Sandbox's own records.

    Returns ``{"complete", "reason", "projects": {project: reason},
    "invalid_records": [compose project], "leases": [lease file], "all"}``: a
    project is referenced by its runtime directory, a lifetime record that is
    not ``reaped``, this host's stack registry or host state, or an apply lease
    (``host-apply-<project>-<environment>.lease``). An invalid lifetime record
    protects every project its name could belong to; a deploy-src lease on
    ``hosts`` protects all (``all``). An unreadable source of truth makes the
    answer incomplete, which keeps every source.
    """
    home = Path(sandbox_home)
    projects: dict[str, str] = {}
    invalid_records: list[str] = []
    leases: list[str] = []
    out = {"complete": True, "reason": None, "projects": projects, "invalid_records": invalid_records,
           "leases": leases, "all": None}

    def fail(reason: str) -> dict:
        out.update(complete=False, reason=reason)
        return out

    runtime_hosts = home / "runtime" / "hosts"
    try:
        for name in os.listdir(runtime_hosts):
            projects.setdefault(name, "hosted_runtime")
    except FileNotFoundError:
        pass
    except OSError:
        return fail("hosted_runtime_unreadable")
    from sandbox.hosting.lifetime import hoststore

    store = hoststore.Store(home)
    if not _listable(store.root):
        return fail("lifetime_records_unreadable")
    records, invalid = store.load()
    for record in records.values():
        if record.state != "reaped":
            projects.setdefault(record.project, "lifetime_record")
    invalid_records.extend(sorted(invalid))
    registry = home / "runtime" / "stacks" / "registry.json"
    try:
        from sandbox.hosting import stack_registry

        stacks = stack_registry.read(registry)["stacks"].values()
    except Exception:  # noqa: BLE001 -- unreadable registry keeps everything
        return fail("stack_registry_unreadable")
    for item in stacks:
        if isinstance(item, Mapping) and isinstance(item.get("project"), str):
            projects.setdefault(item["project"], "stack_record")
    state_file = home / "runtime" / "hosts.json"
    if state_file.exists() or state_file.is_symlink():
        try:
            from sandbox.core._hosting import load_host_state

            hosts = load_host_state(state_file).get("hosts") or {}
        except Exception:  # noqa: BLE001
            return fail("host_state_unreadable")
        for key in hosts:
            parts = str(key).split("/")
            if len(parts) != 3:
                return fail("host_state_unreadable")
            projects.setdefault(parts[1], "host_state")
    lease_dir = home / ".sandbox"
    try:
        for name in os.listdir(lease_dir):
            if name.startswith("host-apply-") and (name.endswith(".lease") or name.endswith(".rollback.reserve")):
                leases.append(name)
    except FileNotFoundError:
        pass
    except OSError:
        return fail("apply_leases_unreadable")
    lease_records = home / "runtime" / "resources" / "leases"
    try:
        if (lease_records / "hosts.json").exists():
            out["all"] = "leased"
    except OSError:
        return fail("lease_records_unreadable")
    return out


def container_rows(run: Runner) -> list[dict] | None:
    """Every container (stopped too), as :func:`docker_objects` reports them."""
    ids = _ids(run, ["docker", "ps", "-aq", "--no-trunc"])
    if ids is None:
        return None
    rows = _inspect(run, ["container"], ids) if ids else []
    if rows is None:
        return None
    return [_container_row(item) for item in rows if isinstance(item, Mapping)]


def container_details(run: Runner, ids: Iterable[str]) -> list[dict] | None:
    """Fresh rows for the named containers; a vanished one is dropped, None when unreadable."""
    wanted = list(dict.fromkeys(str(value) for value in ids if value))
    if not wanted:
        return []
    rows = _inspect(run, ["container"], wanted)
    if rows is None:
        return None
    return [_container_row(item) for item in rows if isinstance(item, Mapping)]


def workspace_stack(run: Runner, workspace: str) -> dict | None:
    """Every container, volume and network a workspace's stack teardown would remove.

    The same discovery :func:`~sandbox.resources.workspace_teardown.teardown_workspace_stack`
    makes (every Compose project the workspace owns, found from the engine),
    listed by full identity so a preview can name each one and the teardown
    can be held to exactly that set. Each entry also says what could keep it:
    a volume another project's container uses, a network with an outside
    endpoint. None when the engine cannot be read; a checkout that is not a
    workspace owns no stack.
    """
    from sandbox.resources.workspace_teardown import owns_compose_project

    empty = {"projects": [], "containers": [], "volumes": [], "networks": []}
    if not isinstance(workspace, str) or "-workspace-" not in workspace:
        return empty
    label_format = '{{.Label "com.docker.compose.project"}}'
    projects: list[str] = []
    for argv in (["docker", "ps", "-a", "--format", label_format],
                 ["docker", "volume", "ls", "--format", label_format]):
        names = _ids(run, argv)
        if names is None:
            return None
        projects += [name for name in names if owns_compose_project(workspace, name)
                     and name not in projects]
    out = {"projects": sorted(projects), "containers": [], "volumes": [], "networks": []}
    members: set[str] = set()
    for project in sorted(projects):
        label = "label=com.docker.compose.project=" + project
        ids = _ids(run, ["docker", "ps", "-aq", "--no-trunc", "--filter", label])
        if ids is None:
            return None
        rows = _inspect(run, ["container"], ids) if ids else []
        if rows is None:
            return None
        for row in rows:
            if isinstance(row, Mapping) and row.get("Id"):
                item = _container_row(row)
                item["project"] = project
                out["containers"].append(item)
                members.add(item["id"])
        volumes = _ids(run, ["docker", "volume", "ls", "-q", "--filter", label])
        if volumes is None:
            return None
        vrows = _inspect(run, ["volume"], volumes) if volumes else []
        if vrows is None:
            return None
        for row in vrows:
            if isinstance(row, Mapping) and row.get("Name"):
                out["volumes"].append({"name": str(row["Name"]), "project": project,
                                       "labels": dict(row.get("Labels") or {})})
        networks = _ids(run, ["docker", "network", "ls", "-q", "--no-trunc", "--filter", label])
        if networks is None:
            return None
        nrows = _inspect(run, ["network"], networks) if networks else []
        if nrows is None:
            return None
        for row in nrows:
            if isinstance(row, Mapping) and row.get("Id"):
                out["networks"].append({"id": str(row["Id"]), "name": str(row.get("Name") or ""),
                                        "project": project, "labels": dict(row.get("Labels") or {}),
                                        "endpoints": sorted(str(key) for key in (row.get("Containers") or {}))})
    for volume in out["volumes"]:
        users = _ids(run, ["docker", "ps", "-aq", "--no-trunc", "--filter", "volume=" + volume["name"]])
        if users is None:
            return None
        volume["outside_users"] = sorted(user for user in users if user not in members)
    for network in out["networks"]:
        network["outside_endpoints"] = [item for item in network.pop("endpoints") if item not in members]
    return out


def valid_pin_name(name: Any) -> bool:
    return isinstance(name, str) and _PIN_NAME.fullmatch(name) is not None and ".." not in name


def read_pins(root: str | Path) -> tuple[dict, bool]:
    """``(pins, readable)``; a missing file is an empty, readable pin set."""
    path = Path(root) / PINS_FILE
    try:
        descriptor = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return {}, True
    except OSError:
        return {}, False
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            return {}, False
        with os.fdopen(descriptor, "rb") as handle:
            descriptor = -1
            raw = handle.read(1024 * 1024 + 1)
    except OSError:
        return {}, False
    finally:
        if descriptor >= 0:
            os.close(descriptor)
    if len(raw) > 1024 * 1024:
        return {}, False
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return {}, False
    pins = value.get("pins") if isinstance(value, dict) else None
    if not isinstance(pins, dict) or not all(valid_pin_name(key) for key in pins):
        return {}, False
    return dict(pins), True


def write_pins(root: str | Path, pins: Mapping[str, Any]) -> None:
    directory = Path(root)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = directory / PINS_FILE
    temporary = directory / f".{PINS_FILE}.{os.getpid()}"
    body = json.dumps({"schema": 1, "pins": dict(sorted(pins.items()))},
                      sort_keys=True, indent=2) + "\n"
    descriptor = os.open(str(temporary), os.O_CREAT | os.O_WRONLY | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    try:
        os.write(descriptor, body.encode())
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    os.replace(temporary, path)


# --------------------------------------------------------------------------
# host-local orphans: admission locks, runtime/wp-*, follow work, plan files
# --------------------------------------------------------------------------

ADMISSION_LOCK = re.compile(r"^\.sandbox-admission-(?P<digest>[0-9a-f]{32})\.lock$")
WP_DIR = re.compile(r"^wp-[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
# sandbox.hosting.follow.spec.NAME_RE; a work directory under any other name
# is never listed, so never removed.
FOLLOW_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
ORPHAN_WALK_LIMIT = 200000
PLAN_READ_LIMIT = 16 * 1024 * 1024
REGISTRY_READ_LIMIT = 64 * 1024 * 1024
FOLLOW_LOCK_SUFFIXES = (".state", ".apply")


def contained_dir(sandbox_home: Path, *parts: str) -> Path | None:
    """``<home>/<parts>`` when no part below the home is a symlink or a non-directory.

    None when a part is a symlink, is not a directory, cannot be read, or
    the resolved path is not the resolved home joined with ``parts``. A
    missing part is fine: the path is returned and listing it finds nothing.
    """
    home = Path(sandbox_home)
    current = home
    for part in parts:
        current = current / part
        try:
            info = current.lstat()
        except FileNotFoundError:
            return home.joinpath(*parts)
        except OSError:
            return None
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            return None
    try:
        if Path(os.path.realpath(current)) != Path(os.path.realpath(home)).joinpath(*parts):
            return None
    except OSError:
        return None
    return current


def _read_regular(path: Path, limit: int) -> bytes | None:
    """A regular file's bytes, never through a symlink; None when unsafe or too large.

    FileNotFoundError propagates so a caller can tell "absent" from "unreadable".
    """
    descriptor = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0))
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            return None
        chunks, total = [], 0
        while True:
            chunk = os.read(descriptor, 1024 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > limit:
                return None
            chunks.append(chunk)
        return b"".join(chunks)
    except OSError:
        return None
    finally:
        os.close(descriptor)


def _canonical(path: Path) -> str:
    try:
        return os.path.realpath(str(path))
    except OSError:
        return os.path.normpath(str(path))


def _dir_entry(path: Path, *, deadline: float) -> dict | None:
    """Identity, newest activity and size of one directory child; None when gone."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    except OSError:
        return {"path": str(path), "canonical": str(path), "uid": None, "device": None,
                "inode": None, "symlink": False, "is_dir": False, "newest_mtime": None,
                "size_bytes": None, "walk_complete": False}
    link = stat.S_ISLNK(info.st_mode)
    directory = stat.S_ISDIR(info.st_mode)
    newest, size, complete = ((info.st_mtime, None, True) if link or not directory
                              else _walk_newest(path, limit=ORPHAN_WALK_LIMIT, deadline=deadline))
    return {"path": str(path), "canonical": _canonical(path), "uid": info.st_uid,
            "device": info.st_dev, "inode": info.st_ino, "symlink": link, "is_dir": directory,
            "newest_mtime": newest, "size_bytes": size, "walk_complete": complete}


def admission_key(deploy_src: Path, name: str) -> str:
    """The digest :func:`sandbox.workspaces.content.checkout_guard` names its lock by."""
    path = (Path(deploy_src) / name).resolve(strict=False)
    return hashlib.sha256(str(path).encode()).hexdigest()[:32]


def _admission_present(deploy_src: Path, names: Iterable[str]) -> frozenset:
    # Every entry but a lock (hidden staging directories too): a lock whose
    # checkout may exist under any name is never an orphan.
    return frozenset(admission_key(deploy_src, name) for name in names
                     if not ADMISSION_LOCK.fullmatch(name))


def _admission_entry(path: Path, digest: str, present: frozenset) -> dict | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    except OSError:
        return {"name": path.name, "path": str(path), "canonical": str(path), "digest": digest,
                "uid": None, "device": None, "inode": None, "symlink": False, "regular": False,
                "mtime": None, "size_bytes": None, "has_matching_entry": True}
    return {"name": path.name, "path": str(path), "canonical": _canonical(path), "digest": digest,
            "uid": info.st_uid, "device": info.st_dev, "inode": info.st_ino,
            "symlink": stat.S_ISLNK(info.st_mode), "regular": stat.S_ISREG(info.st_mode),
            "mtime": info.st_mtime, "size_bytes": getattr(info, "st_blocks", 0) * 512,
            "has_matching_entry": digest in present}


def admission_locks(sandbox_home: Path, *, uid: int | None = None) -> dict:
    """``deploy-src/.sandbox-admission-<digest>.lock`` files and whether a checkout matches.

    Incomplete when ``deploy-src`` is a symlink, escapes the home or cannot
    be listed: then no lock is selected.
    """
    owner = os.geteuid() if uid is None else uid
    root = contained_dir(sandbox_home, "deploy-src")
    if root is None:
        return {"complete": False, "reason": "deployment_root_unsafe_path", "items": [],
                "owner_uid": owner}
    try:
        names = sorted(os.listdir(root))
    except FileNotFoundError:
        return {"complete": True, "items": [], "owner_uid": owner}
    except OSError:
        return {"complete": False, "reason": "deployment_root_unreadable", "items": [],
                "owner_uid": owner}
    present = _admission_present(root, names)
    items = []
    for name in names:
        match = ADMISSION_LOCK.fullmatch(name)
        if match is None:
            continue
        entry = _admission_entry(root / name, match.group("digest"), present)
        if entry is not None:
            items.append(entry)
    return {"complete": True, "items": items, "owner_uid": owner}


def admission_lock_has_checkout(deploy_src: Path, digest: str, names: Iterable[str] | None = None) -> bool:
    """Whether a ``deploy-src`` entry now hashes to ``digest``; raises OSError when unlistable.

    ``names`` is a listing already read (by descriptor) from ``deploy_src``.
    """
    listed = os.listdir(deploy_src) if names is None else list(names)
    return digest in _admission_present(deploy_src, listed)


def admission_lock_state(sandbox_home: Path, path: str | Path) -> dict | None:
    """Fresh state of one lock; None when absent. Raises OSError when ``deploy-src`` is unreadable."""
    target = Path(path)
    match = ADMISSION_LOCK.fullmatch(target.name)
    root = contained_dir(sandbox_home, "deploy-src")
    if match is None or root is None:
        raise OSError("unsafe_path")
    present = _admission_present(root, os.listdir(root))
    return _admission_entry(target, match.group("digest"), present)


def registered_instances(sandbox_home: Path) -> tuple[frozenset, bool, str | None]:
    """Instance names in ``runtime/registry.json``: ``(names, readable, reason)``.

    A missing file is an empty, readable registry. A symlinked, oversized or
    corrupt file, or an entry without an instance name, is unreadable.
    """
    root = contained_dir(sandbox_home, "runtime")
    if root is None:
        return frozenset(), False, "runtime_unsafe_path"
    try:
        raw = _read_regular(root / "registry.json", REGISTRY_READ_LIMIT)
    except FileNotFoundError:
        return frozenset(), True, None
    except OSError:
        return frozenset(), False, "registry_unreadable"
    if raw is None:
        return frozenset(), False, "registry_unreadable"
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return frozenset(), False, "registry_corrupt"
    instances = value.get("instances", {}) if isinstance(value, dict) else None
    if not isinstance(instances, dict):
        return frozenset(), False, "registry_corrupt"
    names: set[str] = set()
    for entry in instances.values():
        name = entry.get("instance") if isinstance(entry, dict) else None
        if not isinstance(name, str) or not name:
            return frozenset(), False, "registry_entry_without_instance"
        names.add(name)
    return frozenset(names), True, None


def lease_names(sandbox_home: Path) -> tuple[frozenset, bool]:
    """Names held by ``runtime/resources/leases/*.json``; unreadable is ``(empty, False)``."""
    root = contained_dir(sandbox_home, "runtime", "resources", "leases")
    if root is None:
        return frozenset(), False
    try:
        children = os.listdir(root)
    except FileNotFoundError:
        return frozenset(), True
    except OSError:
        return frozenset(), False
    names = set()
    for child in children:
        if not child.endswith(".json"):
            continue
        try:
            raw = _read_regular(root / child, 1024 * 1024)
            payload = json.loads((raw or b"").decode("utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            return frozenset(), False
        if not isinstance(payload, dict) or not isinstance(payload.get("name"), str):
            return frozenset(), False
        names.add(payload["name"])
    return frozenset(names), True


def _wp_dir_entry(path: Path, *, deadline: float, registered: frozenset, registry_ok: bool) -> dict | None:
    entry = _dir_entry(path, deadline=deadline)
    if entry is None:
        return None
    instance = path.name[3:]
    entry.update(name=path.name, instance=instance,
                 registered=(instance in registered) if registry_ok else None)
    return entry


def orphan_wp_dirs(sandbox_home: Path, *, budget_seconds: float = 60.0,
                   uid: int | None = None) -> dict:
    """``runtime/wp-<instance>`` directories with their registry, lease and activity state.

    ``registry_readable`` false keeps every one (the policy never selects
    them); an unsafe or unlistable ``runtime`` makes the answer incomplete.
    """
    owner = os.geteuid() if uid is None else uid
    root = contained_dir(sandbox_home, "runtime")
    out: dict[str, Any] = {"complete": True, "items": [], "owner_uid": owner}
    if root is None:
        return {**out, "complete": False, "reason": "runtime_unsafe_path"}
    deadline = time.monotonic() + budget_seconds
    try:
        names = sorted(name for name in os.listdir(root) if WP_DIR.fullmatch(name))
    except FileNotFoundError:
        return out
    except OSError:
        return {**out, "complete": False, "reason": "runtime_unreadable"}
    registered, registry_ok, registry_reason = registered_instances(sandbox_home)
    leases, leases_ok = lease_names(sandbox_home)
    out.update(registry_readable=registry_ok, registry_reason=registry_reason,
               leases_readable=leases_ok, leases=sorted(leases))
    for name in names:
        entry = _wp_dir_entry(root / name, deadline=deadline, registered=registered,
                              registry_ok=registry_ok)
        if entry is not None:
            out["items"].append(entry)
    return out


def orphan_wp_dir_state(sandbox_home: Path, path: str | Path, *, deadline: float) -> dict | None:
    """Fresh state of one ``runtime/wp-*`` directory with a fresh registry and lease read."""
    registered, registry_ok, registry_reason = registered_instances(sandbox_home)
    leases, leases_ok = lease_names(sandbox_home)
    entry = _wp_dir_entry(Path(path), deadline=deadline, registered=registered,
                          registry_ok=registry_ok)
    if entry is None:
        return None
    entry.update(registry_readable=registry_ok, registry_reason=registry_reason,
                 leases_readable=leases_ok, leases=sorted(leases))
    return entry


def _lock_held(path: Path) -> bool | None:
    """Whether another holder has ``path`` flocked; False when absent, None when unreadable.

    The probe takes a shared lock for an instant and releases it.
    """
    try:
        descriptor = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0))
    except FileNotFoundError:
        return False
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            return None
        try:
            fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        except OSError:
            return None
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        return False
    finally:
        os.close(descriptor)


def follow_declared(sandbox_home: Path) -> tuple[frozenset, bool]:
    """Follow names with a ``follows/<name>.json``; unreadable ``follows/`` is ``(empty, False)``."""
    root = contained_dir(sandbox_home, "runtime", "hosting", "follow", "follows")
    if root is None:
        return frozenset(), False
    try:
        names = os.listdir(root)
    except FileNotFoundError:
        return frozenset(), True
    except OSError:
        return frozenset(), False
    return frozenset(name[:-5] for name in names if name.endswith(".json")), True


def _follow_lock_held(sandbox_home: Path, name: str) -> bool | None:
    locks = contained_dir(sandbox_home, "runtime", "hosting", "follow", "locks")
    if locks is None:
        return None
    held = False
    for suffix in FOLLOW_LOCK_SUFFIXES:
        state = _lock_held(locks / f"{name}{suffix}")
        if state is None:
            return None
        held = held or state
    return held


def _follow_entry(sandbox_home: Path, path: Path, *, deadline: float, declared: frozenset,
                  declared_ok: bool) -> dict | None:
    entry = _dir_entry(path, deadline=deadline)
    if entry is None:
        return None
    name = path.name
    is_declared = (name in declared) if declared_ok else None
    entry.update(name=name, declared=is_declared,
                 lock_held=_follow_lock_held(sandbox_home, name) if is_declared is False else None)
    return entry


def orphan_follow_work(sandbox_home: Path, *, budget_seconds: float = 60.0,
                       uid: int | None = None) -> dict:
    """``runtime/hosting/follow/work/<name>`` with whether ``follows/<name>.json`` exists."""
    owner = os.geteuid() if uid is None else uid
    out: dict[str, Any] = {"complete": True, "items": [], "owner_uid": owner}
    root = contained_dir(sandbox_home, "runtime", "hosting", "follow", "work")
    if root is None:
        return {**out, "complete": False, "reason": "follow_store_unsafe_path"}
    deadline = time.monotonic() + budget_seconds
    try:
        names = sorted(name for name in os.listdir(root) if FOLLOW_NAME.fullmatch(name))
    except FileNotFoundError:
        return out
    except OSError:
        return {**out, "complete": False, "reason": "follow_work_unreadable"}
    declared, declared_ok = follow_declared(sandbox_home)
    out["follows_readable"] = declared_ok
    for name in names:
        entry = _follow_entry(sandbox_home, root / name, deadline=deadline, declared=declared,
                              declared_ok=declared_ok)
        if entry is not None:
            out["items"].append(entry)
    return out


def orphan_follow_work_state(sandbox_home: Path, path: str | Path, *, deadline: float) -> dict | None:
    declared, declared_ok = follow_declared(sandbox_home)
    entry = _follow_entry(sandbox_home, Path(path), deadline=deadline, declared=declared,
                          declared_ok=declared_ok)
    if entry is not None:
        entry["follows_readable"] = declared_ok
    return entry


def resource_plan_state(path: str | Path) -> dict | None:
    """One ``runtime/resource-plans/*.json`` file: identity, ``expires_at`` and ``state``."""
    target = Path(path)
    try:
        info = target.lstat()
    except FileNotFoundError:
        return None
    except OSError:
        return {"name": target.name, "path": str(target), "canonical": str(target), "uid": None,
                "device": None, "inode": None, "symlink": False, "regular": False, "mtime": None,
                "size_bytes": None, "expires_at": None, "state": None}
    entry = {"name": target.name, "path": str(target), "canonical": _canonical(target),
             "uid": info.st_uid, "device": info.st_dev, "inode": info.st_ino,
             "symlink": stat.S_ISLNK(info.st_mode), "regular": stat.S_ISREG(info.st_mode),
             "mtime": info.st_mtime, "size_bytes": getattr(info, "st_blocks", 0) * 512,
             "expires_at": None, "state": None}
    if entry["regular"] and info.st_size <= PLAN_READ_LIMIT:
        try:
            raw = _read_regular(target, PLAN_READ_LIMIT)
            value = json.loads((raw or b"").decode("utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, UnicodeDecodeError, ValueError):
            value = None
        if isinstance(value, dict):
            entry["expires_at"] = _epoch(value.get("expires_at"))
            entry["state"] = value.get("state") if isinstance(value.get("state"), str) else None
    return entry


def resource_plans(sandbox_home: Path, *, uid: int | None = None) -> dict:
    owner = os.geteuid() if uid is None else uid
    out: dict[str, Any] = {"complete": True, "items": [], "owner_uid": owner}
    root = contained_dir(sandbox_home, "runtime", "resource-plans")
    if root is None:
        return {**out, "complete": False, "reason": "resource_plans_unsafe_path"}
    try:
        names = sorted(os.listdir(root))
    except FileNotFoundError:
        return out
    except OSError:
        return {**out, "complete": False, "reason": "resource_plans_unreadable"}
    for name in names:
        if name.startswith(".") or not name.endswith(".json"):
            continue
        entry = resource_plan_state(root / name)
        if entry is not None:
            out["items"].append(entry)
    return out


def host_orphans(sandbox_home: Path, *, uid: int | None = None,
                 budget_seconds: float = 120.0) -> dict:
    """The four host-local orphan collectors, each bounded and complete or not on its own."""
    share = max(budget_seconds / 2, 1.0)
    return {
        "admission_locks": admission_locks(sandbox_home, uid=uid),
        "orphan_wp_dirs": orphan_wp_dirs(sandbox_home, budget_seconds=share, uid=uid),
        "orphan_follow_work": orphan_follow_work(sandbox_home, budget_seconds=share, uid=uid),
        "resource_plans": resource_plans(sandbox_home, uid=uid),
    }


# --------------------------------------------------------------------------
# safety evidence the probe does not report as complete/incomplete
# --------------------------------------------------------------------------

def _listable(path: Path) -> bool:
    """A directory that is readable, or absent (nothing registered there)."""
    try:
        os.listdir(path)
        return True
    except FileNotFoundError:
        return True
    except OSError:
        return False


def hosted_registry_readable(sandbox_home: Path) -> bool:
    return all(_listable(path) for path in (
        sandbox_home / "runtime" / "hosts", sandbox_home / "deploy-src" / "hosts"))


def lease_records_readable(sandbox_home: Path) -> bool:
    root = sandbox_home / "runtime" / "resources" / "leases"
    try:
        children = os.listdir(root)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    for name in children:
        if not name.endswith(".json"):
            continue
        try:
            payload = json.loads((root / name).read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError):
            return False
        if not isinstance(payload, dict) or not isinstance(payload.get("name"), str):
            return False
    return True


def hosted_image_refs(sandbox_home: Path, *, max_files: int = 2000) -> tuple[frozenset, bool]:
    """Image references named by registered hosted sites' Compose files."""
    refs: set[str] = set()
    count = 0
    for root in (sandbox_home / "deploy-src" / "hosts", sandbox_home / "runtime" / "hosts"):
        try:
            projects = sorted(os.listdir(root))
        except FileNotFoundError:
            continue
        except OSError:
            return frozenset(refs), False
        for project in projects:
            base = root / project
            for current, directories, files in os.walk(base, followlinks=False):
                depth = Path(current).relative_to(base).parts
                if len(depth) >= 3 or ".git" in depth or "node_modules" in depth:
                    directories[:] = []
                directories[:] = [item for item in directories
                                  if item not in {".git", "node_modules", "vendor"}]
                for name in files:
                    if not name.endswith((".yml", ".yaml")):
                        continue
                    count += 1
                    if count > max_files:
                        return frozenset(refs), False
                    try:
                        text = (Path(current) / name).read_text(encoding="utf-8", errors="replace")
                    except OSError:
                        return frozenset(refs), False
                    for line in text.splitlines():
                        match = _IMAGE_LINE.match(line)
                        if match:
                            refs.add(match.group("ref"))
    return frozenset(refs), True


# --------------------------------------------------------------------------
# attribution (sizes only; never decides a removal)
# --------------------------------------------------------------------------

def du_bytes(run: Runner, path: str | Path, *, privileged: bool = False,
             timeout: float = DU_TIMEOUT) -> int | None:
    argv = ["du", "-x", "-s", "-k", str(path)]
    if privileged:
        argv = ["sudo", "-n", *argv]
    code, out, _err = run(argv, timeout)
    if code != 0:
        return None
    try:
        return int(out.split()[0]) * 1024
    except (ValueError, IndexError):
        return None


def _docker_root_bytes(run: Runner, root: Path, timeout: float) -> tuple[int | None, int | None]:
    """``root`` and its ``containers`` (log) directory, from one walk."""
    code, out, _err = run(["sudo", "-n", "du", "-x", "-k", "-d", "1", str(root)], timeout)
    sizes: dict[str, int] = {}
    for line in out.splitlines() if code == 0 else ():
        kilobytes, _tab, path = line.partition("\t")
        if kilobytes.isdigit():
            sizes[path] = int(kilobytes) * 1024
    return sizes.get(str(root)), sizes.get(str(root / "containers"))


def privileged_allowed(run: Runner, timeout: float = 10.0) -> bool:
    code, _out, _err = run(["sudo", "-n", "true"], timeout)
    return code == 0


def capacity(path: str | Path = "/") -> dict | None:
    try:
        usage = shutil.disk_usage(str(path))
    except OSError:
        return None
    return {"total_bytes": usage.total, "used_bytes": usage.used, "available_bytes": usage.free}


def attribution_sizes(run: Runner, *, sandbox_home: Path, user_home: Path,
                      cotenant_paths: Iterable[str] = (), privileged: bool | None = None,
                      homes_root: Path = Path("/home"), budget_seconds: float = 300.0,
                      measure_deploy: bool = False) -> dict:
    """Sizes for the run record's whole-disk reconciliation.

    Unprivileged: Sandbox runtime and home-directory leftovers. With
    ``sudo -n`` (never prompting): the Docker and containerd roots, container
    logs, declared co-tenant paths and other users' homes.
    """
    final_deadline = time.monotonic() + budget_seconds
    # Home leftovers are report-only: they get half the budget at most.
    deadline = time.monotonic() + budget_seconds / 2
    sizes: dict[str, Any] = {"privileged": False, "unreadable": {}}

    def time_left(key: str) -> float | None:
        left = deadline - time.monotonic()
        if left < 1:
            sizes["unreadable"][key] = "measurement budget exhausted"
            return None
        return min(DU_TIMEOUT, left)

    def measure(key: str, path: Path, *, elevated: bool = False) -> int | None:
        timeout = time_left(key)
        if timeout is None:
            return None
        value = du_bytes(run, path, privileged=elevated, timeout=timeout)
        if value is None:
            sizes["unreadable"][key] = ("not readable without privilege" if not elevated
                                        else "measurement failed")
        return value

    sizes["runtime"] = measure("runtime", sandbox_home / "runtime")
    if measure_deploy:
        # One du counts hardlinked .git objects once; per-entry sizes count
        # them in every checkout that shares them.
        sizes["deployment_sources"] = measure("deployment_sources", sandbox_home / "deploy-src")
    # deploy-src is measured by the probe's directory index; measure the rest
    # of the Sandbox home child by child so it is never walked twice.
    other = 0
    try:
        for name in sorted(os.listdir(sandbox_home)):
            path = sandbox_home / name
            if name in {"deploy-src", "runtime"} or path.is_symlink():
                continue
            value = measure("sandbox_other", path)
            other += value or 0
    except OSError:
        sizes["unreadable"]["sandbox_other"] = "sandbox home unreadable"
    sizes["sandbox_other"] = other
    leftovers: dict[str, int] = {}
    try:
        children = sorted(os.listdir(user_home))
    except OSError:
        children = []
        sizes["unreadable"]["home_leftovers"] = "home directory unreadable"
    for name in children:
        path = user_home / name
        try:
            if path.resolve() == sandbox_home.resolve() or path.is_symlink():
                continue
        except OSError:
            continue
        left = deadline - time.monotonic()
        if left < 1:
            sizes["unreadable"]["home_leftovers"] = "measurement budget exhausted"
            break
        value = du_bytes(run, path, timeout=min(30.0, left))
        if isinstance(value, int) and value >= 10 ** 8:
            leftovers[name] = value
        elif value is None:
            leftovers.setdefault("_unmeasured", 0)
    sizes["home_leftovers"] = sum(v for k, v in leftovers.items() if not k.startswith("_"))
    sizes["home_leftovers_top"] = dict(sorted(
        ((k, v) for k, v in leftovers.items() if not k.startswith("_")),
        key=lambda item: -item[1])[:10])
    if privileged is None and final_deadline - time.monotonic() >= 1:
        privileged = privileged_allowed(run, min(10.0, final_deadline - time.monotonic()))
    allowed = bool(privileged)
    if not allowed:
        for key in ("docker_root", "containerd_root", "container_logs", "cotenant_other_owner"):
            sizes["unreadable"][key] = "not readable without privilege"
        return sizes
    sizes["privileged"] = True
    deadline = final_deadline
    timeout = time_left("docker_root")
    sizes["docker_root"], sizes["container_logs"] = (
        (None, None) if timeout is None else _docker_root_bytes(run, Path("/var/lib/docker"), timeout))
    for key in ("docker_root", "container_logs"):
        if sizes[key] is None:
            sizes["unreadable"].setdefault(key, "measurement failed" if timeout is not None
                                           else "measurement budget exhausted")
    sizes["containerd_root"] = measure("containerd_root", Path("/var/lib/containerd"), elevated=True)
    measured_roots: list[Path] = []
    other: dict[str, int] = {}
    own = user_home.resolve()
    roots: list[Path] = [Path(item) for item in cotenant_paths if str(item).startswith("/")]
    try:
        roots += [homes_root / name for name in sorted(os.listdir(homes_root))]
    except OSError:
        pass
    for root in roots:
        try:
            resolved = root.resolve()
        except OSError:
            continue
        if resolved == own or own in resolved.parents or resolved in own.parents:
            continue
        if any(resolved == done or done in resolved.parents for done in measured_roots):
            continue
        value = measure("cotenant:" + str(root), root, elevated=True)
        if isinstance(value, int):
            other[str(root)] = value
            measured_roots.append(resolved)
    sizes["cotenant_other_owner"] = sum(other.values())
    sizes["cotenant_other_owner_top"] = dict(sorted(other.items(), key=lambda item: -item[1])[:10])
    return sizes


__all__ = [
    "activity_mtime", "attribution_sizes", "build_cache_total", "capacity", "default_run", "docker_objects",
    "du_bytes", "git_state", "hosted_image_refs", "hosted_registry_readable", "image_state",
    "lease_records_readable", "privileged_allowed", "process_paths", "read_pins",
    "hosted_sources", "hosted_source_state", "hosted_references", "container_rows",
    "privileged_process_scan", "privileged_process_targets",
    "hosted_sources_root", "hosted_source_path_safe", "mount_targets", "mounted_within", "workspace_stack",
    "tmp_item_state", "tmp_items", "valid_pin_name", "volume_state", "write_pins",
    "admission_key", "admission_lock_has_checkout", "admission_lock_state", "admission_locks",
    "contained_dir", "follow_declared", "host_orphans", "lease_names", "orphan_follow_work", "orphan_follow_work_state",
    "orphan_wp_dir_state", "orphan_wp_dirs", "registered_instances", "resource_plan_state",
    "resource_plans",
]
