from __future__ import annotations

import hashlib
import inspect
import json
import subprocess
from typing import Callable

from sandbox.services.process import ProcessResult

from .adapters import ProviderSnapshot
from .attribution import DeepAttribution
from .models import (
    CleanupCandidate,
    CleanupItemOutcome,
    NetworkLifecycle,
    ResourceObservation,
    StorageTarget,
    utc_now,
)


_REMOTE_PROGRAM = r"""
import errno
import fcntl
import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
import platform
import re
import select
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time

REQUEST = json.loads(__REQUEST__)
# remove_tree_nofollow as a standalone program, for the one sudo retry.
PRIVILEGED_REMOVER = __PRIVILEGED_REMOVER__
HOME = Path(os.environ.get("SANDBOX_HOME") or (Path.home() / "sandbox")).resolve()
# The home as configured, before resolving: a trusted root for removal walks too.
HOME_AS_GIVEN = os.path.abspath(os.environ.get("SANDBOX_HOME") or str(Path.home() / "sandbox"))
RUNTIME = HOME / "runtime"
DEPLOY = HOME / "deploy-src"
SB = HOME / "sb-src" / "sb"
BUDGET_SECONDS = max(float(REQUEST.get("budget_seconds", 15)), 0.5)
START = time.monotonic()
DEADLINE = START + max(BUDGET_SECONDS - 2, 0.25)
PHASE = "startup"
ENVELOPE = None
# (resources, outcomes) measured so far, so a crash later in the scan still
# reports every category that already finished.
PROGRESS = None
DIRECTORY_CACHE_PATH = RUNTIME / "resources" / "directory-index.json"
# A deep status takes the walk the nightly cleanup saved: walking a large host
# again takes 20 minutes, so it never fits an interactive budget.
DIRECTORY_CACHE_TTL = max(float(REQUEST.get("directory_cache_ttl") or (
    129600 if REQUEST.get("deep") else 21600)), 0)
DIRECTORY_CACHE_MODE = str(REQUEST.get("directory_cache") or "auto")
# Keep each inspect response comfortably below the bounded stdout cap.  A
# large container environment or mount list must not invalidate every row.
DOCKER_INSPECT_BATCH_SIZE = 10
# cache_only is the always-available fast path: read the cached host index,
# never walk the disk, and never pay for engine inventory.
FAST = DIRECTORY_CACHE_MODE == "cache_only"
# "reuse" reads the saved index whatever its age and never walks the disk, like
# cache_only, but still inventories the engine.  The panel uses it while the
# walk itself runs on its own (sandbox/resources/index_refresh.py).
SAVED_INDEX_ONLY = DIRECTORY_CACHE_MODE in {"cache_only", "reuse"}
# Rows below this size are noise for a host-attribution report; dropping them
# while streaming keeps a full-depth walk inside a bounded response.
DIRECTORY_MIN_BYTES = max(int(REQUEST.get("directory_min_bytes") or 33554432), 0)
DIRECTORY_MAX_ROWS = 100000
JOB_ROWS = str(RUNTIME / "jobs") + "/"
DIRECTORY_DEPTH = min(max(int(REQUEST.get("directory_depth") or 6), 1), 12)


INDEX_ROWS = {}
INDEX_MANAGED_ROWS = {}
ROOT_INDEX = None


def indexed_size(path):
    # Reuse one host walk instead of paying for a du per managed path.
    return INDEX_ROWS.get(str(path))


def indexed_resource_size(path):
    return INDEX_MANAGED_ROWS.get(str(path), indexed_size(path))


def emit(payload):
    sys.stdout.write(json.dumps(payload, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def enter_phase(phase):
    # Re-publish the envelope naming the step now running, so a probe killed
    # at its deadline still says which step stalled.  Once lifecycle evidence
    # is in, each envelope also carries every resource and category outcome
    # measured so far: a kill then loses only the step that was running.
    global PHASE
    PHASE = phase
    if ENVELOPE is None:
        return
    ENVELOPE["category_outcomes"][0]["phase"] = phase
    if PROGRESS is None:
        emit(ENVELOPE)
        return
    measured_resources, measured_outcomes = PROGRESS
    checkpoint = dict(ENVELOPE)
    checkpoint["resources"] = list(measured_resources)
    checkpoint["category_outcomes"] = [{
        "category": "remote_probe", "status": "partial",
        "reason": "probe_incomplete_in_" + phase, "phase": phase,
    }] + [item for item in measured_outcomes if isinstance(item, dict)]
    emit(checkpoint)

BYTE_SIZE = re.compile(
    r"^([0-9]+(?:\.[0-9]+)?)\s*([kmgtpe]?i?b)?$", re.I,
)

def byte_count(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if not isinstance(value, str):
        return None
    match = BYTE_SIZE.fullmatch(value.strip())
    if not match:
        return None
    unit = (match.group(2) or "b").lower()
    powers = {
        "b": 0,
        "kb": 1, "kib": 1,
        "mb": 2, "mib": 2,
        "gb": 3, "gib": 3,
        "tb": 4, "tib": 4,
        "pb": 5, "pib": 5,
        "eb": 6, "eib": 6,
    }
    power = powers.get(unit)
    if power is None:
        return None
    return int(float(match.group(1)) * (1024 ** power))

def rid(kind, locator):
    return kind + "-" + hashlib.sha256(locator.encode()).hexdigest()[:20]

TIMEOUT_TOOL = shutil.which("timeout")


def bounded(argv, seconds):
    # An elevated child runs as root, so this unprivileged probe cannot
    # signal it; only a bound that runs *inside* sudo can stop it on time.
    if TIMEOUT_TOOL and list(argv[:2]) == ["sudo", "-n"]:
        return list(argv[:2]) + [
            TIMEOUT_TOOL, "-k", "1", f"{max(seconds, 0.01):.3f}",
        ] + list(argv[2:])
    return list(argv)


def spawn(argv, stderr=subprocess.PIPE, env=None):
    # Start a child in its own session so the whole tree stays killable.
    #
    # ``sudo`` forks the real worker, so killing only the direct child leaves
    # the worker alive holding the stdout pipe; the parent then blocks past its
    # own budget.  A dedicated session lets one killpg end the whole tree.
    return subprocess.Popen(
        argv, text=True, stdout=subprocess.PIPE, stderr=stderr,
        start_new_session=True, env=env, errors="replace",
    )


def terminate(process):
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (OSError, ProcessLookupError):
        try:
            process.kill()
        except OSError:
            pass


def run(argv, timeout):
    remaining = min(float(timeout), DEADLINE - time.monotonic())
    if remaining <= 0:
        return 124, "", "overall budget exhausted"
    try:
        process = spawn(bounded(argv, remaining))
    except OSError:
        return 127, "", "unavailable"
    try:
        stdout, stderr = process.communicate(timeout=remaining)
        return process.returncode, (stdout or "")[:4000000], (stderr or "")[:4096]
    except subprocess.TimeoutExpired:
        terminate(process)
        try:
            stdout, stderr = process.communicate(timeout=0.25)
        except subprocess.TimeoutExpired as exc:
            stdout = (exc.stdout or b"").decode(errors="replace")
            stderr = (exc.stderr or b"").decode(errors="replace")
        return 124, (stdout or "")[:4000000], ((stderr or "") + "\ntimed out")[:4096]


def only_vanished(errors):
    # du exits 1 when a file disappears between listing and reading it, which
    # some file always does during a long walk of a live host.  The walk is
    # still whole.  Any other message, or more than the bound, is not.
    errors.seek(0)
    text = errors.read(1048577)
    lines = text.splitlines()
    return bool(lines) and len(text) <= 1048576 and all(
        line.endswith(b": No such file or directory") for line in lines
    )


def walk_rows(argv, timeout, multiplier, keep_prefixes=(), *, keep_paths=()):
    # Stream a directory walk, keeping material and managed rows only.
    #
    # Returns ``(rows, status)``. A walk that runs out of time keeps every
    # row it already produced instead of discarding the whole measurement.
    deadline = min(time.monotonic() + float(timeout), DEADLINE)
    rows = []
    if deadline <= time.monotonic():
        return rows, "timed_out"
    prefixes = tuple(prefix.rstrip("/") for prefix in keep_prefixes)
    # A file, not a pipe: nobody reads the messages during the walk, and a full
    # pipe would stop it.
    try:
        errors = tempfile.TemporaryFile()
    except OSError:  # a full disk is when this report matters most
        errors = open(os.devnull, "w+b")
    try:
        # The C locale, because only_vanished() reads the messages.
        command = bounded(argv, deadline - time.monotonic())
        process = spawn(["env", "LC_ALL=C", *command], errors)
    except OSError:
        errors.close()
        return rows, "unavailable"
    state = "timed_out"
    pending = b""
    try:
        while len(rows) < DIRECTORY_MAX_ROWS:
            waiting = deadline - time.monotonic()
            if waiting <= 0:
                break
            # Read the ready descriptor directly so a buffered readline never
            # waits for a newline or leaves buffered rows behind select().
            if not select.select([process.stdout], (), (), waiting)[0]:
                break
            chunk = os.read(process.stdout.fileno(), 65536)
            if not chunk:
                try:
                    code = process.wait(timeout=max(deadline - time.monotonic(), 0))
                except subprocess.TimeoutExpired:
                    break
                if code == 0 or (code == 1 and only_vanished(errors)):
                    state = "complete"
                elif code not in {124, 137}:
                    state = "unavailable"
                break
            *lines, pending = (pending + chunk).split(b"\n")
            if len(pending) > 65536:
                state = "unavailable"
                break
            for raw in lines:
                line = raw.decode(errors="replace")
                parts = line.split("\t", 1) if "\t" in line else line.split(None, 1)
                if len(parts) != 2 or not parts[1]:
                    continue
                try:
                    measured = int(parts[0]) * multiplier
                except ValueError:
                    continue
                path = parts[1].rstrip("/") or "/"
                # Skip small job directories, which can outnumber the row cap.
                keep_managed = path in keep_paths or any(
                    path == prefix or (path.startswith(prefix + "/")
                        and not path.startswith(JOB_ROWS)
                        and path.count("/", len(prefix) + 1) <= 1)
                    for prefix in prefixes
                )
                if measured < 0 or (measured < DIRECTORY_MIN_BYTES and not keep_managed):
                    continue
                rows.append((measured, path))
                if len(rows) >= DIRECTORY_MAX_ROWS:
                    state = "truncated"
                    break
    finally:
        if process.poll() is None:
            terminate(process)
        try:
            process.stdout.close()
            errors.close()
        except OSError:
            pass
        try:
            process.wait(timeout=0.25)
        except subprocess.TimeoutExpired:
            pass
    return rows, state


def walk_budget():
    # A refresh exists to finish the walk, so it keeps most of the budget;
    # an ordinary deep pass leaves room for the other categories.
    remaining = DEADLINE - time.monotonic()
    share = 0.9 if DIRECTORY_CACHE_MODE == "refresh" else 0.7
    return max(min(remaining * share, remaining - 5), 0.0)


def directory_cache_read():
    try:
        payload = json.loads(DIRECTORY_CACHE_PATH.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return None
    if not isinstance(payload, dict) or not isinstance(payload.get("mounts"), dict):
        return None
    return payload


def directory_cache_write(payload):
    try:
        DIRECTORY_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        staging = DIRECTORY_CACHE_PATH.with_name(
            DIRECTORY_CACHE_PATH.name + "." + str(os.getpid()) + ".staging",
        )
        staging.write_text(
            json.dumps(payload, separators=(",", ":")), encoding="utf-8",
        )
        os.replace(staging, DIRECTORY_CACHE_PATH)
    except (OSError, UnicodeError, ValueError):
        return False
    return True


def directory_rows(value):
    if not isinstance(value, list):
        return {}
    return {os.path.normpath(path): measured for row in value
            if isinstance(row, (list, tuple)) and len(row) == 2
            for measured, path in (row,)
            if type(measured) is int and measured >= 0
            and isinstance(path, str) and path.startswith("/")}


def directory_index(mount, argv, multiplier, timeout, keep_prefixes):
    # Return a ranked directory index for one mount, cache-first.
    #
    # A full host walk cannot finish inside an interactive budget on a large
    # host, so the walk result is cached with its timestamp and completeness
    # and reused until it expires.  The caller always learns which one it got.
    # Always read the store so a refresh of one mount cannot drop another.
    cached = directory_cache_read()
    entry = (
        (cached or {}).get("mounts", {}).get(mount)
        if cached and DIRECTORY_CACHE_MODE != "refresh" else None
    )
    now = time.time()
    if isinstance(entry, dict) and isinstance(entry.get("rows"), list):
        created = entry.get("created_at")
        created = created if type(created) in {int, float} and 0 < created <= now else 0
        age = now - created
        fresh = age <= DIRECTORY_CACHE_TTL
        if (fresh and entry.get("complete")) or SAVED_INDEX_ONLY:
            paths = directory_rows(entry["rows"])
            cached_rows = [(measured, path) for path, measured in paths.items()]
            INDEX_ROWS.update(paths)
            INDEX_MANAGED_ROWS.update(directory_rows(entry.get("managed_rows")))
            return {
                "rows": cached_rows,
                "complete": bool(entry.get("complete")) and mount in paths,
                "created_at": created or None,
                "age_seconds": int(age),
                "stale": not fresh,
                "source": "cache",
            }
    if SAVED_INDEX_ONLY:
        return {
            "rows": [], "complete": False, "created_at": None,
            "age_seconds": None, "stale": True, "source": "cache_missing",
        }
    rows, state = walk_rows(argv, timeout, multiplier, keep_prefixes, keep_paths={mount})
    complete = state == "complete" and any(path == mount for _, path in rows)
    if state == "complete" and not complete:
        state = "unavailable"
    INDEX_ROWS.update({path: measured for measured, path in rows})
    index = {
        "rows": rows, "complete": complete, "created_at": now,
        "age_seconds": 0, "stale": False, "source": "scan", "scan_state": state,
    }
    if rows:
        # Read again: another walk may have finished while this one ran.
        cached = directory_cache_read()
        payload = cached if isinstance(cached, dict) else {"mounts": {}}
        if not isinstance(payload.get("mounts"), dict):
            payload["mounts"] = {}
        previous = payload["mounts"].get(mount)
        # Never replace a complete walk with a truncated one, however old the
        # complete one is: its age is reported, a missing subtree is not.
        if complete or not (
            isinstance(previous, dict) and previous.get("complete")
        ):
            payload["mounts"][mount] = {
                "created_at": now, "complete": complete,
                "rows": [[measured, path] for measured, path in rows],
            }
            if DOCKER_DATA_ROOT is not None:
                payload["docker_root"] = str(DOCKER_DATA_ROOT)
            payload["schema_version"] = 1
            index["cached"] = directory_cache_write(payload)
    return index

# Paths a bounded multi-path walk did not reach before its share of the
# budget ran out. Repeating one ``du`` per path for them would spend the rest
# of the budget on the same slow subtree, so they report ``timed_out``.
UNREACHED_PATHS = set()


def index_paths(paths, seconds, elevated=False, count_links=False):
    # Measure many paths with one streamed ``du -s`` under one budget.
    #
    # Each path lands in INDEX_ROWS as soon as du finishes it, so a walk that
    # runs out of time still answers every path it completed.  Returns the
    # paths left unmeasured and whether the walk stopped on its deadline.
    paths = [str(path) for path in paths]
    if not paths:
        return [], False
    started = time.monotonic()
    seconds = max(min(float(seconds), DEADLINE - started), 0.01)
    argv = (["sudo", "-n"] if elevated else []) + ["du", "-x", "-k", "-s"]
    if count_links:
        # du counts an inode once per invocation; worktrees that share
        # hard-linked objects must each report their full size, as a
        # separate per-path du would.
        argv.append("-l")
    argv.extend(paths)
    wanted = set(paths)
    rows, state = walk_rows(argv, seconds, 1024, keep_paths=wanted)
    INDEX_ROWS.update({path: measured for measured, path in rows if path in wanted})
    missing = [path for path in paths if path not in INDEX_ROWS]
    deadline_hit = state == "timed_out"
    if deadline_hit:
        UNREACHED_PATHS.update(missing)
    return missing, deadline_hit


def path_present(path):
    # Path.exists() raises PermissionError for a path under a root-only
    # directory (/var/lib/docker/*); such a path exists for an elevated du.
    try:
        return path.exists()
    except PermissionError:
        return True
    except OSError:
        return False


def budget_share(fraction, reserve=3.0):
    remaining = DEADLINE - time.monotonic()
    return max(min(remaining * fraction, remaining - reserve), 0.5)


_CACHED_DIRECTORY_ROWS = None


def cached_directory_size(path):
    # A fresh host index from an earlier ``--refresh``/``--deep`` answers the
    # host breakdown without walking again.  Read only; never written here.
    global _CACHED_DIRECTORY_ROWS
    if _CACHED_DIRECTORY_ROWS is None:
        _CACHED_DIRECTORY_ROWS = {}
        cached = directory_cache_read() if DIRECTORY_CACHE_MODE != "refresh" else None
        now = time.time()
        for entry in ((cached or {}).get("mounts") or {}).values():
            if not isinstance(entry, dict) or not isinstance(entry.get("rows"), list):
                continue
            try:
                age_seconds = max(now - float(entry.get("created_at") or 0), 0)
            except (TypeError, ValueError):
                continue
            if age_seconds > DIRECTORY_CACHE_TTL:
                continue
            for item in entry["rows"]:
                if isinstance(item, (list, tuple)) and len(item) == 2:
                    try:
                        _CACHED_DIRECTORY_ROWS[str(item[1])] = int(item[0])
                    except (TypeError, ValueError):
                        continue
    return _CACHED_DIRECTORY_ROWS.get(str(path))


def failed_outcome(category, exc):
    # One category's failure is reported on its own; the probe keeps going.
    return {
        "category": category, "status": "unavailable",
        "reason": "category_failure_isolated",
        "error_type": type(exc).__name__,
        "next_step": "retry sb resources status"
        + ((" --remote " + str(REQUEST.get("remote_name")))
           if REQUEST.get("remote_name") else "")
        + " --thorough; if it fails again, file sb feedback naming this category",
    }


def budget_outcome(category, status):
    # A category that ran out of budget says so and names the retry that
    # finishes it, instead of a bare ``timed_out``.
    outcome = {"category": category, "status": status}
    if status == "timed_out":
        remote = REQUEST.get("remote_name")
        target = " --remote " + str(remote) if remote else ""
        outcome["reason"] = "probe_budget_exhausted"
        outcome["next_step"] = (
            "sb resources status" + target + " --deep --refresh --budget 1800"
            " --detach --request-id " + datetime.now(timezone.utc).strftime("storage-refresh-%Y%m%dT%H%M%SZ")
            + " --json builds the host index as a durable job; "
            "keep that identity on replay, retain the accepted job_id, and read job-status/job-output; then"
            " sb resources status" + target + " --fast reads it"
        )
    return outcome


def size(path, thorough):
    indexed = indexed_resource_size(path)
    if indexed is not None:
        return "measured", indexed, None
    if not thorough:
        return "not_measured", None, None
    if str(path) in UNREACHED_PATHS:
        return "timed_out", None, "measurement timed out"
    code, out, _err = run(["du", "-sk", str(path)], 8)
    if code == 124:
        return "timed_out", None, "measurement timed out"
    if code:
        return "unavailable", None, "measurement unavailable"
    try:
        return "measured", int(out.split()[0]) * 1024, None
    except (ValueError, IndexError):
        return "unavailable", None, "measurement unavailable"

def age(path):
    try:
        return max(int(time.time() - path.stat().st_mtime), 0)
    except OSError:
        return None

def owner(labels):
    if not isinstance(labels, dict):
        return None
    project = labels.get("com.docker.compose.project")
    working = str(labels.get("com.docker.compose.project.working_dir") or "")
    if isinstance(project, str) and project and (
        project.startswith("sandbox-")
        or "/sandbox/" in working
        or working.endswith("/sandbox")
    ):
        return project
    return None

def load_workspace_projection():
    # Read ownership through the installed typed application boundary.
    try:
        from sandbox.application.context import workspace_ownership_projection
        return workspace_ownership_projection()
    except Exception:
        return None

def _reference_counts(value):
    # Missing reference evidence is unknown, not an observed zero.
    names = ("leases", "containers", "jobs", "mounts")
    if not isinstance(value, dict):
        return tuple((name, None) for name in names), True
    normalized = {}
    for name in names:
        count = value.get(name)
        if count is None:
            normalized[name] = None
        elif isinstance(count, int) and not isinstance(count, bool) and count >= 0:
            normalized[name] = count
        else:
            return (), False
    return tuple(sorted(normalized.items())), True

def workspace_owner_details(projection, resource_type, resource_id):
    # Resolve one exact binding; never infer ownership from a label/path.
    unavailable = {
        "owner_kind": "unknown", "owner_id": None,
        "evidence": ("workspace_index_unavailable",), "protected": False,
        "lifecycle": "indeterminate", "active_references": {},
        "observed_at": None, "active": False,
    }
    if not isinstance(projection, dict):
        return unavailable
    records = projection.get("records", projection.get("workspaces"))
    if not isinstance(records, list):
        return unavailable
    counts = projection.get("counts") or {}
    projection_generation = projection.get(
        "index_generation", projection.get("generation"))
    valid_lifecycles = {
        "provisioning", "ready", "resetting", "destroying", "destroyed",
        "indeterminate",
    }
    incomplete = any(
        isinstance(counts.get(key), int) and counts.get(key) > 0
        for key in ("unresolved", "conflict", "incomplete")
    )
    if (isinstance(projection_generation, bool) or
            not isinstance(projection_generation, int)):
        incomplete = True
    if not records:
        incomplete = True
    matches = set()
    for record in records:
        if not isinstance(record, dict):
            incomplete = True
            continue
        if record.get("complete") is False:
            incomplete = True
            continue
        if (projection_generation is not None and
                record.get("index_generation") != projection_generation):
            incomplete = True
            continue
        workspace_id = record.get("workspace_id")
        if not isinstance(workspace_id, str) or not workspace_id:
            incomplete = True
            continue
        lifecycle = record.get("lifecycle")
        status = record.get("status")
        observed_at = record.get("observed_at")
        if (record.get("owner_kind") != "workspace" or
                not isinstance(lifecycle, str) or
                lifecycle.lower() not in valid_lifecycles or
                not isinstance(status, str) or
                not isinstance(observed_at, str) or not observed_at):
            incomplete = True
            continue
        if lifecycle.lower() in {
            "invalid", "incomplete", "unresolved", "conflict", "indeterminate",
            "tombstoned",
        } or status.lower() in {
            "invalid", "incomplete", "unresolved", "conflict", "indeterminate",
            "tombstoned",
        }:
            incomplete = True
            continue
        reference_counts, references_valid = _reference_counts(
            record.get("active_references"),
        )
        if not references_valid:
            incomplete = True
            continue
        reference_active = any(
            count is not None and count > 0 for _name, count in reference_counts
        )
        for binding in record.get("bindings") or ():
            if not isinstance(binding, dict):
                incomplete = True
                continue
            binding_type = binding.get("resource_type", binding.get("type"))
            binding_id = binding.get("resource_id", binding.get("id"))
            if binding_type != resource_type or binding_id != resource_id:
                continue
            binding_status = str(binding.get("status") or "owned").lower()
            if binding_status not in {"owned", "active", "retained", "ready"}:
                incomplete = True
                continue
            matches.add((
                workspace_id, binding_status, reference_active,
                lifecycle.lower(), reference_counts, observed_at,
            ))
    if len(matches) == 1:
        workspace_id, _status, reference_active, lifecycle, reference_counts, observed_at = next(iter(matches))
        evidence = ("workspace_binding", resource_type)
        if reference_active:
            evidence += ("workspace_active_reference",)
        return {
            "owner_kind": "workspace", "owner_id": workspace_id,
            "evidence": evidence, "protected": True,
            "lifecycle": lifecycle, "active_references": dict(reference_counts),
            "observed_at": observed_at, "active": reference_active,
        }
    if len(matches) > 1:
        return {
            **unavailable,
            "evidence": ("workspace_alias_collision", resource_type),
        }
    return {
        **unavailable,
        "evidence": (
            "workspace_index_incomplete" if incomplete else "workspace_binding_missing",
        ),
    }

def workspace_owner(projection, resource_type, resource_id):
    # Backward-compatible owner tuple for existing remote consumers.
    details = workspace_owner_details(projection, resource_type, resource_id)
    return (
        details["owner_kind"], details["owner_id"],
        tuple(details["evidence"]), bool(details["protected"]),
    )

def _json_rows(text):
    try:
        value = json.loads(text or "[]")
    except (TypeError, json.JSONDecodeError):
        return None
    if isinstance(value, dict):
        value = [value]
    if not isinstance(value, list) or any(
        not isinstance(item, dict) for item in value
    ):
        return None
    return value

def docker_inventory(*, budget=None):
    outcomes = []
    inventory = {
        "containers": [], "volumes": [], "networks": [], "images": [],
        "build_cache": [],
    }
    deadline = DEADLINE if budget is None else min(DEADLINE, time.monotonic() + budget)

    def inventory_run(argv, timeout):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return 124, "", "inventory budget exhausted"
        return run(argv, min(timeout, remaining))
    # Container metadata (state, labels, mounts) decides what is safe to clean,
    # so it is read in full first.  ``--size`` makes the engine walk every
    # writable layer; container_sizes() pays for that last, inside its own
    # share of the budget, so it cannot starve images, build cache and the
    # deployment roots measured after the engine inventory.
    commands = (
        ("containers", ["docker", "ps", "-aq"], ["docker", "inspect"]),
        ("volumes", ["docker", "volume", "ls", "-q"], ["docker", "volume", "inspect"]),
        ("networks", ["docker", "network", "ls", "-q"], ["docker", "network", "inspect"]),
        ("images", ["docker", "image", "ls", "--all", "-q"], ["docker", "image", "inspect"]),
    )
    for key, list_argv, inspect_argv in commands:
        category = "docker_" + key
        code, out, _err = inventory_run(list_argv, 10)
        identifiers = list(dict.fromkeys(out.split()))
        list_failed = code != 0
        if not identifiers:
            outcomes.append({
                "category": category,
                "status": (
                    "timed_out" if code == 124 else
                    "unavailable" if list_failed else "complete"
                ),
            })
            continue
        rows = []
        inspect_failed = False
        inspect_timed_out = False
        # Keep argv bounded and retain rows from successful batches when a
        # container disappears during inspection or one batch times out.
        for offset in range(0, len(identifiers), DOCKER_INSPECT_BATCH_SIZE):
            batch = identifiers[
                offset:offset + DOCKER_INSPECT_BATCH_SIZE
            ]
            code, inspected, _err = inventory_run(inspect_argv + batch, 20)
            parsed = _json_rows(inspected)
            if parsed is not None:
                rows.extend(parsed)
            if code == 124:
                inspect_timed_out = True
                inspect_failed = True
                if time.monotonic() >= deadline:
                    break
            elif code != 0 or parsed is None or len(parsed) < len(batch):
                # Usually an object removed between the listing and this
                # inspect (CI jobs create and remove containers all the time).
                # One gone object must not mark the whole engine inventory
                # incomplete, which leaves every workspace UNKNOWN; ask for
                # each missing one alone and accept only "no such object".
                found = set()
                for row in parsed or ():
                    for field in ("Id", "Name"):
                        value = str(row.get(field) or "")
                        found.add(value[7:] if value.startswith("sha256:") else value)
                found.discard("")
                for identifier in batch:
                    if any(value == identifier or value.startswith(identifier) for value in found):
                        continue
                    one_code, one_out, one_err = inventory_run(inspect_argv + [identifier], 10)
                    one = _json_rows(one_out)
                    if one_code == 0 and one:
                        rows.extend(one)
                    elif one_code != 124 and "no such" in (one_err or "").lower():
                        continue
                    else:
                        inspect_failed = True
                        if one_code == 124:
                            inspect_timed_out = True
        inventory[key] = rows
        if not inspect_failed and not list_failed:
            status = "complete"
        elif rows:
            status = "timed_out" if inspect_timed_out else "partial"
        else:
            status = (
                "timed_out" if inspect_timed_out or code == 124
                else "unavailable"
            )
        outcomes.append({"category": category, "status": status})
    code, out, _err = inventory_run(
        ["docker", "buildx", "du", "--format=json"], 20,
    )
    build_rows = []
    build_failed = code != 0
    for line in out.splitlines():
        if not line.strip():
            continue
        try:
            value = json.loads(line)
        except (TypeError, json.JSONDecodeError):
            build_failed = True
            continue
        if isinstance(value, dict):
            build_rows.append(value)
        else:
            build_failed = True
    inventory["build_cache"] = build_rows
    if not build_failed:
        status = "complete"
    elif build_rows:
        status = "timed_out" if code == 124 else "partial"
    else:
        status = "timed_out" if code == 124 else "unavailable"
    outcomes.append({"category": "docker_build_cache", "status": status})
    sized = inventory["containers"]
    if REQUEST.get("target_kind") and REQUEST.get("target_locator"):
        # A targeted revalidation reports one row; size only that one.
        target = str(REQUEST.get("target_locator"))
        sized = [
            row for row in sized
            if REQUEST.get("target_kind") == "container"
            and str(row.get("Id") or row.get("Name") or "") == target
        ]
    container_sizes(sized, deadline=deadline)
    inventory["containers_complete"] = any(
        row.get("category") == "docker_containers" and row.get("status") == "complete"
        for row in outcomes)
    return inventory, outcomes


# How the last container_sizes() pass ended: complete, partial (a container
# vanished) or timed_out (its budget share ran out).
CONTAINER_SIZE_STATE = "not_measured"


def container_sizes(rows, share=0.35, *, deadline=None):
    # Add SizeRw to inspected container rows, bounded to a share of what is
    # left so the deployment and artifact categories still get measured.
    global CONTAINER_SIZE_STATE
    by_id = {}
    for row in rows:
        identifier = str(row.get("Id") or "")
        if identifier:
            by_id[identifier] = row
    identifiers = list(by_id)
    stop = min(time.monotonic() + budget_share(share), deadline or DEADLINE)
    state = "complete"
    for offset in range(0, len(identifiers), DOCKER_INSPECT_BATCH_SIZE):
        left = stop - time.monotonic()
        if left <= 0.05:
            state = "timed_out"
            break
        batch = identifiers[offset:offset + DOCKER_INSPECT_BATCH_SIZE]
        code, out, _err = run(
            ["docker", "inspect", "--type=container", "--size",
             "--format={{.Id}} {{json .SizeRw}}"]
            + batch,
            min(20.0, left),
        )
        for line in (out or "").splitlines():
            parts = line.split()
            if len(parts) != 2 or parts[0] not in by_id:
                continue
            try:
                value = json.loads(parts[1])
            except ValueError:
                continue
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                by_id[parts[0]]["SizeRw"] = value
        if code == 124:
            state = "timed_out"
            break
        if code != 0:
            state = "partial"
    CONTAINER_SIZE_STATE = state
    return state

def review_metadata(kind: str, record: dict, containers: list[dict], containers_complete: bool = False):
    # Allow only review fields; exclude Env, commands, mounts and health output.
    import re
    sensitive = re.compile(r'(?i)(token|password|passphrase|authorization|cookie|credential|secret|key|(?:^|[._-])auth(?:entication|orization)?(?:$|[._-]))')
    def labels(values):
        if not isinstance(values, dict):
            return {}
        return {str(key): '[redacted]' if sensitive.search(str(key)) or 'PRIVATE KEY-----' in str(value) else
                re.sub(r'(?i)(?:[a-z]+://[^\s/@:]+:[^\s/@]+@|(?:bearer|basic)\s+\S+|(?:token|password|secret|credential)\s*[=:]\s*\S+|(?:gh[pousr]_|github_pat_|sk-(?:proj-)?|sk_live_|xox[baprs]-|AIza)[A-Za-z0-9_-]{16,}|(?:AKIA|ASIA)[A-Z0-9]{16})', '[redacted]', str(value))
                for key, value in values.items() if isinstance(value, (str, int, bool))}
    identity = str(record.get('Id') or record.get('Name') or '')
    result = {'engine_id': identity, 'references_complete': bool(containers_complete),
              'created_at': record.get('Created') or record.get('CreatedAt'),
              'labels': labels((record.get('Config') or {}).get('Labels')
                               if kind in {'image', 'container'} else record.get('Labels'))}
    if kind == 'image':
        result.update(aliases=list(record.get('RepoTags') or ()), digests=list(record.get('RepoDigests') or ()),
                      container_ids=sorted({str(row['Id']) for row in containers
                                            if row.get('Image') == identity and row.get('Id')}))
    elif kind == 'container':
        state = record.get('State') or {}
        result.update(image_id=record.get('Image'), restart_count=record.get('RestartCount'),
                      health_status=(state.get('Health') or {}).get('Status'), state={key: state[key] for key in (
            'Status', 'Running', 'Paused', 'Restarting', 'OOMKilled', 'Dead', 'ExitCode',
            'StartedAt', 'FinishedAt') if key in state and isinstance(state[key], (str, bool, int))})
    elif kind == 'volume':
        result.update(driver=record.get('Driver'), options=labels(record.get('Options')),
                      container_ids=sorted({str(row['Id']) for row in containers if row.get('Id')
                          and any(mount.get('Type') == 'volume' and mount.get('Name') == identity
                                  for mount in row.get('Mounts') or ())}))
    result['labels_redacted'] = any(value == '[redacted]' or '[redacted]' in value
                                    for key in ('labels', 'options') for value in result.get(key, {}).values())
    return result


def observation(kind, locator, display, owner_kind, owner_id, classification,
                size_state, size_bytes, reclaimable, references=(), evidence=(),
                errors=(), capacity_accounted=False, lifecycle=None,
                active_references=(), allocation_state=None,
                allocation_pool=None, cleanup_eligible=False,
                last_observed=None, engine_identity=None, engine=None):
    value = {
        "resource_id": rid(kind, locator + ("\0" + engine_identity if engine_identity else "")),
        "kind": kind,
        "locator": locator,
        "display_name": display,
        "owner": {"kind": owner_kind, "id": owner_id},
        "classification": classification,
        "size_state": size_state,
        "size_bytes": size_bytes,
        "reclaimable_bytes": reclaimable,
        "capacity_accounted": bool(capacity_accounted),
        "age_seconds": None,
        "references": list(references),
        "evidence": list(evidence),
        "errors": list(errors),
    }
    if engine is not None:
        value["engine"] = engine
    if kind == "network":
        value.update({
            "lifecycle": lifecycle or "indeterminate",
            "active_references": {
                str(key): count for key, count in active_references
            } if not isinstance(active_references, dict) else dict(active_references),
            "allocation": {
                "state": allocation_state or "unknown",
                "pool": allocation_pool,
            },
            "cleanup_eligible": bool(cleanup_eligible),
            "last_observed": last_observed,
        })
    return value

def deep_finding(kind, identity, display, observed_bytes, filesystem_id=None,
                 owner_kind=None, owner_id=None, capacity_accounted=False,
                 overlap="unknown", activity="unknown",
                 guidance="monitoring_only", evidence=(), limitations=(),
                 unique_bytes=None, shared_bytes=None,
                 potentially_reclaimable_bytes=None):
    return {
        "finding_id": rid(kind, identity),
        "kind": kind,
        "display_name": display,
        "filesystem_id": filesystem_id,
        "owner": {"kind": owner_kind, "id": owner_id},
        "observed_bytes": max(int(observed_bytes), 0),
        "capacity_accounted": bool(capacity_accounted),
        "overlap": overlap,
        "activity": activity,
        "guidance": guidance,
        "evidence": list(evidence),
        "limitations": list(limitations),
        "unique_bytes": unique_bytes,
        "shared_bytes": shared_bytes,
        "potentially_reclaimable_bytes": potentially_reclaimable_bytes,
    }

def mount_topology():
    # Return sanitized mount topology without publishing sources or options.
    rows = {}
    try:
        lines = Path("/proc/self/mountinfo").read_text(errors="replace").splitlines()
    except OSError:
        return rows
    for line in lines:
        parts = line.split()
        try:
            separator = parts.index("-")
            mount_id, parent_mount_id = parts[0], parts[1]
            device = parts[2]
            mount_point = (
                parts[4].replace("\\040", " ").replace("\\011", "\t")
                .replace("\\012", "\n").replace("\\134", "\\")
            )
            filesystem_type = parts[separator + 1]
            mount_options = frozenset(parts[5].split(","))
        except (IndexError, ValueError):
            continue
        rows[mount_point] = {
            "mount_id": mount_id,
            "parent_mount_id": parent_mount_id,
            "device": device,
            "filesystem_type": filesystem_type,
            "writable": "rw" in mount_options,
            "mount_flags": sorted(
                mount_options.intersection({
                    "ro", "rw", "nodev", "nosuid", "noexec", "relatime",
                })
            ),
        }
    return rows

def df_rows():
    topology = mount_topology()
    code, out, _err = run(["df", "-Pk"], 5)
    rows = []
    if code == 0:
        for index, line in enumerate(out.splitlines()):
            if index == 0 and "filesystem" in line.lower():
                continue
            parts = line.split(None, 5)
            if len(parts) != 6 or not parts[5].startswith("/"):
                continue
            try:
                total = int(parts[1]) * 1024
                used = int(parts[2]) * 1024
                available = int(parts[3]) * 1024
            except ValueError:
                continue
            topology_row = topology.get(parts[5], {})
            rows.append({
                "source": parts[0],
                "mount_point": parts[5],
                "mount_id": topology_row.get("mount_id"),
                "parent_mount_id": topology_row.get("parent_mount_id"),
                "device": topology_row.get("device"),
                "filesystem_type": topology_row.get(
                    "filesystem_type", "unknown",
                ),
                "writable": topology_row.get(
                    "writable", os.access(parts[5], os.W_OK),
                ),
                "mount_flags": topology_row.get("mount_flags", []),
                "total_bytes": max(total, 0),
                "used_bytes": max(min(used, total), 0),
                "available_bytes": max(available, 0),
            })
    rows.sort(key=lambda item: (
        len(item["mount_point"]), item["mount_point"],
    ))
    return rows, (
        "complete" if code == 0 and rows else
        "timed_out" if code == 124 else "unavailable"
    )

def mount_for(path, rows):
    target = str(Path(path).resolve(strict=False))
    matches = []
    for row in rows:
        mount = row["mount_point"]
        if target == mount or target.startswith(mount.rstrip("/") + os.sep):
            matches.append(mount)
    return max(matches, key=len) if matches else None

def filesystem_for_device(device, filesystems):
    if not device:
        return None
    def normalized(value):
        text = str(value).lower()
        if ":" in text:
            try:
                major, minor = text.split(":", 1)
                return str(int(major, 10)) + ":" + str(int(minor, 10))
            except ValueError:
                return text
        try:
            encoded = int(text, 0)
            # lsof reports Linux dev_t as hex; decode with Linux's stable
            # userspace major/minor layout instead of the controller OS APIs.
            major = (encoded >> 8) & 0xfff
            minor = (encoded & 0xff) | ((encoded >> 12) & 0xfff00)
            return str(major) + ":" + str(minor)
        except ValueError:
            return text
    expected = normalized(device)
    for item in sorted(
        filesystems, key=lambda value: bool(value.get("selected")), reverse=True,
    ):
        candidate = normalized(item.get("device") or "")
        if candidate == expected:
            return item["filesystem_id"]
    return None

def managed_label(path, docker_root):
    # Name a sandbox-managed path; leave unmanaged host paths unnamed.
    #
    # Managed roots are named by the tool itself, so echoing their relative
    # path discloses nothing new while making the report actionable.
    for root, prefix in (
        (HOME, "Sandbox home"),
        (HOME.parent, "Sandbox host account"),
        (docker_root, "Docker data"),
    ):
        if root is None:
            continue
        root_text = str(root).rstrip("/")
        if not root_text:
            continue
        if path == root_text:
            return prefix
        if path.startswith(root_text + "/"):
            return prefix + "/" + path[len(root_text) + 1:]
    return None


def rank_directory_rows(
    rows, filesystem_id, root, safe_labels=None, docker_root=None,
):
    safe_roots = {
        "/var": "host variable data",
        "/home": "user home data",
        "/root": "root user data",
        "/usr": "system software",
        "/opt": "optional software",
        "/srv": "service data",
        "/tmp": "temporary data",
        "/boot": "boot data",
        "/etc": "host configuration",
        "/var/lib": "host state data",
        "/var/log": "host logs",
        "/var/cache": "host package cache",
        "/var/lib/containerd": "containerd content store",
    }
    safe_roots.update(safe_labels or {})
    by_path = directory_rows(list(rows))
    total = by_path.pop(root.rstrip("/") or "/", None)
    ranked = [(measured, path) for path, measured in by_path.items()]
    ranked.sort(key=lambda item: (item[0], item[1]), reverse=True)
    findings = [
        deep_finding(
            "directory", filesystem_id + ":" + path,
            safe_roots.get(path)
            or managed_label(path, docker_root)
            or ("entry " + str(index + 1)),
            measured,
            filesystem_id=filesystem_id,
            owner_kind="host",
            capacity_accounted=False,
            overlap="directory_root",
            guidance="monitoring_only",
            evidence=("allocated_blocks", "one_filesystem"),
        )
        for index, (measured, path) in enumerate(ranked[:300])
    ]
    paths = {os.path.normpath(path) for _measured, path in ranked}

    def has_measured_ancestor(path):
        # Walk up the path instead of testing every row against every other
        # row: a full-depth walk of a busy host yields tens of thousands of
        # rows, and the pairwise test ran past the probe deadline.
        current = os.path.normpath(path)
        while True:
            parent = os.path.dirname(current)
            if parent == current or not parent:
                return False
            if parent in paths:
                return True
            current = parent

    if total is None and ranked:
        total = sum(measured for measured, path in ranked if not has_measured_ancestor(path))
    return findings, total


def parse_ranked_sizes(
    output, filesystem_id, root, multiplier, safe_labels=None,
    docker_root=None,
):
    rows = []
    for line in output.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) != 2:
            continue
        try:
            measured = int(parts[0]) * multiplier
        except ValueError:
            continue
        rows.append((measured, parts[1].strip()))
    return rank_directory_rows(
        rows, filesystem_id, root, safe_labels, docker_root,
    )

def deleted_open_findings(output, filesystems):
    process = {}
    current = None
    records = []

    def flush():
        nonlocal current
        if current:
            records.append((dict(process), current))
        current = None

    for line in output.splitlines():
        if not line:
            continue
        key, value = line[0], line[1:]
        if key == "p":
            flush()
            process = {"p": value}
        elif key == "c":
            process["c"] = value
        elif key == "f":
            flush()
            current = {"f": value}
        elif current is not None:
            current[key] = value
    flush()
    seen = set()
    grouped = {}
    for process, record in records:
        if record.get("t") not in {"REG", "VREG"}:
            continue
        device, inode = record.get("D"), record.get("i")
        filesystem_id = filesystem_for_device(device, filesystems)
        if filesystem_id is None:
            continue
        selected_filesystem = any(
            item["filesystem_id"] == filesystem_id and item.get("selected")
            for item in filesystems
        )
        pid = process.get("p") or "unknown"
        fd = record.get("f") or ""
        # Request/observe lsof access mode (record.get("a")) only as metadata;
        # allocation comes from stat blocks, never from the access flag.
        try:
            stat_result = os.stat("/proc/" + pid + "/fd/" + fd)
            measured = int(stat_result.st_blocks) * 512
            apparent_fallback = False
        except (AttributeError, OSError, TypeError, ValueError):
            # lsof's size is an apparent-size fallback, explicitly identified
            # below; it must never be treated as exact allocated blocks.
            try:
                measured = int(record.get("s", ""))
            except ValueError:
                continue
            apparent_fallback = True
        if measured <= 0:
            continue
        identity = (
            (device, inode) if device and inode else
            (
                process.get("p", ""), record.get("f", ""),
                record.get("n", ""), str(measured),
            )
        )
        if identity in seen:
            continue
        seen.add(identity)
        key = (filesystem_id, pid)
        previous = grouped.get(key, (0, False, selected_filesystem))
        grouped[key] = (
            previous[0] + measured, previous[1] or apparent_fallback,
            previous[2] and selected_filesystem,
        )
    findings = [
        deep_finding(
            "deleted_open", filesystem_id + ":" + pid,
            "process " + pid, measured,
            filesystem_id=filesystem_id,
            owner_kind="process", owner_id=pid,
            capacity_accounted=selected and not fallback, overlap="none",
            activity="active", guidance="manual",
            evidence=("zero_link_count", "regular_file", "allocated_blocks",
                      "device_filesystem_mapping"),
            limitations=(
                (("apparent_size_fallback",) if fallback else ())
                + (("unselected_filesystem",) if not selected else ())
            ),
        )
        for (filesystem_id, pid), (measured, fallback, selected) in sorted(
            grouped.items(), key=lambda item: (item[1][0], item[0]), reverse=True,
        )
    ]
    return findings, sum(
        item["observed_bytes"] for item in findings
        if item["capacity_accounted"]
    )

def docker_deep_findings(output):
    try:
        payload = json.loads(output)
    except (TypeError, json.JSONDecodeError):
        return [], 0
    if isinstance(payload, list):
        merged = {}
        for section in payload:
            if isinstance(section, dict):
                merged.update(section)
        payload = merged
    if not isinstance(payload, dict):
        return [], 0
    findings = []

    def category_rows(name):
        value = payload.get(name)
        return value if isinstance(value, (list, tuple)) else ()

    def add(kind, identity, display, value, overlap, activity, evidence,
            limitations=("logical_engine_accounting",), unique=None,
            shared=None, reclaimable=None):
        measured = byte_count(value)
        if measured is None:
            return
        unique_value = byte_count(unique)
        shared_value = byte_count(shared)
        reclaimable_value = byte_count(reclaimable)
        findings.append(deep_finding(
            kind, identity, display[:120], measured,
            owner_kind="container_engine", owner_id=identity,
            capacity_accounted=False, overlap=overlap,
            activity=activity, guidance="monitoring_only",
            evidence=evidence,
            limitations=limitations,
            unique_bytes=(measured if unique_value is None else unique_value),
            shared_bytes=(0 if shared_value is None else shared_value),
            potentially_reclaimable_bytes=(
                0 if reclaimable_value is None else reclaimable_value
            ),
        ))

    for row in category_rows("Images"):
        if not isinstance(row, dict):
            continue
        identity = str(row.get("ID") or row.get("Repository") or "")
        if not identity:
            continue
        display = "image " + hashlib.sha256(identity.encode()).hexdigest()[:12]
        unique_value = row.get("UniqueSize")
        if unique_value is None:
            total_value = byte_count(row.get("Size"))
            shared_value = byte_count(row.get("SharedSize"))
            unique_value = (
                max(total_value - shared_value, 0)
                if total_value is not None and shared_value is not None
                else row.get("Size")
            )
        active = str(row.get("Containers") or "0") != "0"
        add(
            "container_image", identity, display,
            unique_value, "shared_layers", "active" if active else "inactive",
            (
                "docker_system_df", "unique_size", "shared_size_reported",
                "potentially_reclaimable" if row.get("Reclaimable") else
                "retained_by_engine",
            ), unique=unique_value, shared=row.get("SharedSize", 0),
            reclaimable=0 if active else unique_value,
        )
    for row in category_rows("Containers"):
        if not isinstance(row, dict):
            continue
        identity = str(row.get("ID") or row.get("Names") or "")
        if identity:
            active = str(row.get("State") or "").lower() == "running"
            add(
                "container", identity,
                "container " + hashlib.sha256(identity.encode()).hexdigest()[:12],
                row.get("Size"), "directory_root",
                "active" if active else "inactive",
                (
                    "docker_system_df", "writable_layer",
                    "potentially_reclaimable" if row.get("Reclaimable") else
                    "retained_by_engine",
                ), reclaimable=0 if active else row.get("Size"),
            )
    for row in category_rows("LocalVolumes"):
        if not isinstance(row, dict):
            continue
        identity = str(row.get("Name") or "")
        if identity:
            active = str(row.get("Links") or "0") != "0"
            add(
                "volume", identity,
                "volume " + hashlib.sha256(identity.encode()).hexdigest()[:12],
                row.get("Size"), "directory_root",
                "active" if active else "inactive",
                (
                    "docker_system_df", "volume_detail",
                    "potentially_reclaimable" if row.get("Reclaimable") else
                    "retained_by_engine",
                ), reclaimable=0 if active else row.get("Size"),
            )
    for row in category_rows("BuildCache"):
        if not isinstance(row, dict):
            continue
        identity = str(row.get("ID") or "")
        if identity:
            active = str(row.get("InUse") or "").lower() == "true"
            add(
                "build_cache", identity,
                "build cache " + identity[:12], row.get("Size"),
                "logical_cache",
                "active" if active else "inactive",
                (
                    "docker_system_df", "build_cache_detail",
                    "potentially_reclaimable" if row.get("Reclaimable") else
                    "retained_by_engine",
                ), reclaimable=0 if active else row.get("Size"),
            )
    findings.sort(key=lambda item: (
        item["observed_bytes"], item["kind"], item["finding_id"],
    ), reverse=True)
    return findings[:100], sum(
        item["observed_bytes"] for item in findings
    )

def deep_attribution(capacity, managed_roots=()):
    global ROOT_INDEX
    deep_started = time.monotonic()
    rows, mount_status = df_rows()
    if not rows:
        rows = [{
            "source": "target",
            "mount_point": "/",
            "total_bytes": capacity["total_bytes"],
            "used_bytes": capacity["used_bytes"],
            "available_bytes": capacity["available_bytes"],
            "filesystem_type": "unknown", "writable": True,
            "mount_id": None, "parent_mount_id": None, "device": None,
            "mount_flags": ["rw"],
        }]
    host_mount = mount_for(Path("/"), rows) or rows[0]["mount_point"]
    sandbox_mount = mount_for(HOME, rows)
    docker_root = docker_data_root()
    docker_mount = mount_for(docker_root, rows) if docker_root else None
    selected = {host_mount: "root"}
    if sandbox_mount and sandbox_mount not in selected:
        selected[sandbox_mount] = "sandbox_home"
    if docker_mount and docker_mount not in selected:
        selected[docker_mount] = "container_data"
    for managed_root in managed_roots:
        managed_mount = mount_for(managed_root, rows)
        if managed_mount and managed_mount not in selected:
            selected[managed_mount] = "managed_root"
    # A bind/alias mount can expose the same filesystem more than once. Select
    # one boundary per device so neither capacity nor allocation is doubled.
    selected_devices = set()
    for mount in list(selected):
        row = next((item for item in rows if item["mount_point"] == mount), {})
        device = row.get("device") or row.get("source") or mount
        if device in selected_devices:
            del selected[mount]
        else:
            selected_devices.add(device)
    elevated = run(["sudo", "-n", "true"], 2)[0] == 0
    prefix = ["sudo", "-n"] if elevated else []
    gdu = shutil.which("gdu")
    scanner = "gdu" if gdu else "du"
    scanner_fallback = not bool(gdu)
    scanner_limitations = ["allocated_blocks_not_exact_physical_ownership"]
    scanner_version = None
    if gdu:
        version_code, version_out, _version_err = run([gdu, "--version"], 2)
        if version_code == 0:
            scanner_version = (version_out.splitlines() or [None])[0]
    filesystems = []
    findings = []
    coverage = [{
        "category": "mount_inventory",
        "boundary_id": None,
        "status": mount_status,
        "duration_ms": max(int((time.monotonic() - deep_started) * 1000), 0),
        "confidence": "high" if mount_status == "complete" else "low",
        "privilege_sufficient": True,
        "reason": None if mount_status == "complete"
        else "mount_inventory_unavailable",
    }]
    directory_allocated = 0
    directory_states = set()
    attribution_rechecks = []
    directory_indexes = {}
    # Managed roots stay in the index at any size so workspace-level and
    # runtime-level attribution survives the noise filter.
    keep_prefixes = tuple(str(path) for path in (
        HOME, DEPLOY, RUNTIME, Path("/var/lib/containerd"),
    )) + ((str(docker_root / "volumes"),) if docker_root else ())
    public_mount_ids = {
        row.get("mount_id"): rid(
            "mount", str(row.get("mount_id")) + "\0" + row["mount_point"],
        )
        for row in rows if row.get("mount_id")
    }
    for ordinal, row in enumerate(rows, start=1):
        mount = row["mount_point"]
        selected_mount = mount in selected
        filesystem_id = rid(
            "filesystem", str(row.get("device") or row.get("source") or "")
            + "\0" + mount,
        )
        category_started = time.monotonic()
        observed = None
        hardlinks = "unavailable"
        reason = None
        nested_mounts = sorted(
            other["mount_point"] for other in rows
            if other["mount_point"] != mount
            and other["mount_point"].startswith(mount.rstrip("/") + "/")
        )
        if selected_mount and (
            time.monotonic() < DEADLINE or SAVED_INDEX_ONLY
        ):
            if gdu:
                argv = prefix + [
                    gdu, "-n", "-p", "-c", "--no-prefix", "-x",
                    "--depth", str(DIRECTORY_DEPTH),
                    "--no-delete", "--no-spawn-shell", "--no-view-file",
                ]
                multiplier = 1
            else:
                argv = prefix + ["du", "-x", "-k", "-d", str(DIRECTORY_DEPTH)]
                multiplier = 1024
            argv.extend("--exclude=" + path for path in nested_mounts)
            argv.append(mount)
            # Leave the rest of the deep pass a share of the budget; a host
            # walk that consumes all of it starves every other category.
            # A refresh exists to finish the walk, so it keeps most of it.
            directory_timeout = walk_budget()
            index = directory_index(
                mount, argv, multiplier, directory_timeout, keep_prefixes,
            )
            if not index["rows"] and gdu and index["source"] == "scan":
                scanner = "du"
                scanner_version = None
                scanner_fallback = True
                scanner_limitations.append("gdu_failed_fell_back_to_du")
                argv = prefix + ["du", "-x", "-k", "-d", str(DIRECTORY_DEPTH)]
                argv.extend("--exclude=" + path for path in nested_mounts)
                argv.append(mount)
                multiplier = 1024
                index = directory_index(
                    mount, argv, multiplier, walk_budget(), keep_prefixes,
                )
            directory_indexes[mount] = index
            if mount == "/":
                ROOT_INDEX = index
            if index["rows"]:
                try:
                    ranked, observed = rank_directory_rows(
                        index["rows"], filesystem_id, mount, {
                        str(HOME): "Sandbox home",
                        str(HOME.parent): "Sandbox host account",
                        str(HOME / "runtime"): "Sandbox runtime data",
                        str(HOME / "deploy-src"):
                            "Sandbox deployment sources",
                        str(HOME / "sb-src"): "Sandbox tool source",
                        str(HOME / "releases"): "Sandbox tool releases",
                        **({
                            str(docker_root): "Docker data root",
                            str(docker_root / "overlay2"):
                                "Docker image and container layers",
                            str(docker_root / "volumes"):
                                "Docker volume data",
                            str(docker_root / "buildkit"):
                                "Docker build cache data",
                            str(docker_root / "containers"):
                                "Docker container metadata and logs",
                            str(docker_root / "image"):
                                "Docker image metadata",
                        } if docker_root else {}),
                        }, docker_root,
                    )
                except Exception:
                    ranked, observed = [], None
                if observed is None:
                    state = "unavailable"
                    reason = "directory_parser_failure"
                else:
                    findings.extend(ranked)
                    state = "complete" if index["complete"] else "partial"
                    hardlinks = "confirmed" if index["complete"] else "partial"
                    if state == "partial":
                        reason = {
                            "timed_out": "directory_measurement_timed_out_with_partial",
                            "truncated": "directory_measurement_row_limit",
                        }.get(index.get("scan_state"), "directory_measurement_failed_with_partial")
                    if index["source"] == "cache":
                        state = "complete" if (
                            index["complete"] and not index["stale"]
                        ) else "partial"
                        reason = (
                            "directory_index_cache_stale" if index["stale"]
                            else None if index["complete"]
                            else "directory_index_cache_partial"
                        )
                    directory_allocated += observed
                    if (index["source"] == "scan" and index["complete"]
                            and time.monotonic() - category_started <= 3):
                        attribution_rechecks.append((
                            mount, observed,
                            "gdu" if multiplier == 1 else "du",
                            tuple(nested_mounts),
                        ))
            else:
                state = "timed_out" if index.get("scan_state") == "timed_out" else "unavailable"
                reason = (
                    "directory_index_cache_missing" if index["source"] == "cache_missing"
                    else "directory_measurement_timed_out" if state == "timed_out"
                    else "directory_measurement_unavailable"
                )
        elif selected_mount:
            state, reason = "timed_out", "overall_budget_exhausted"
            directory_indexes[mount] = {
                "rows": [], "source": "not_measured", "complete": False,
                "stale": True, "age_seconds": None,
            }
        else:
            state, reason = "not_selected", "unrelated_filesystem"
        if selected_mount:
            directory_states.add(state)
        filesystems.append({
            "filesystem_id": filesystem_id,
            "device": row.get("device"),
            "display_name": (
                "root filesystem" if mount == host_mount
                else "filesystem " + str(ordinal)
            ),
            "filesystem_type": row.get("filesystem_type") or "unknown",
            "total_bytes": row["total_bytes"],
            "used_bytes": row["used_bytes"],
            "available_bytes": row["available_bytes"],
            "writable": bool(row.get("writable")),
            "selected": selected_mount,
            "selection_reason": selected.get(mount, "unrelated"),
            "container_data_root": str(docker_root) if docker_root and mount == docker_mount else None,
            "mount_point": mount,
            "status": state,
            "observed_allocated_bytes": observed,
            "hardlink_deduplication": hardlinks,
            "mount_id": public_mount_ids.get(row.get("mount_id")),
            "parent_mount_id": public_mount_ids.get(
                row.get("parent_mount_id"),
            ),
            "capacity_scope_id": rid(
                "capacity", str(row.get("device") or row.get("source") or mount),
            ),
            "mount_flags": row.get("mount_flags") or [
                "rw" if row.get("writable") else "ro"
            ],
            "limitations": (
                ["nested_mount_excluded"]
                if selected_mount and nested_mounts
                and state in {"complete", "partial"} else []
            ),
            "directory_index": ({
                "source": directory_indexes[mount]["source"],
                "complete": directory_indexes[mount]["complete"],
                "stale": directory_indexes[mount]["stale"],
                "age_seconds": directory_indexes[mount]["age_seconds"],
                "row_count": len(directory_indexes[mount]["rows"]),
                "depth": DIRECTORY_DEPTH,
                "minimum_row_bytes": DIRECTORY_MIN_BYTES,
            } if mount in directory_indexes else None),
        })
        coverage.append({
            "category": "directory",
            "boundary_id": filesystem_id,
            "status": state,
            "duration_ms": max(
                int((time.monotonic() - category_started) * 1000), 0,
            ),
            "confidence": (
                "high" if state == "complete"
                else "medium"
                if state in {"partial", "not_selected"} else "low"
            ),
            "privilege_sufficient": (
                elevated or state in {"complete", "partial", "not_selected"}
            ),
            "reason": reason,
        })
    directory_status = (
        "complete" if directory_states == {"complete"}
        else "partial" if "partial" in directory_states
        else "timed_out" if "timed_out" in directory_states else "partial"
    )
    capabilities = [{
        "category": "directory",
        "name": scanner,
        "version": scanner_version,
        "fallback": scanner_fallback,
        "privilege": "elevated" if elevated else "unprivileged",
        "status": directory_status,
        "limitations": scanner_limitations,
    }]
    deleted_started = time.monotonic()
    lsof = shutil.which("lsof")
    deleted_bytes = 0
    if lsof and not FAST and time.monotonic() < DEADLINE:
        try:
            code, out, _err = run(
                prefix + [lsof, "-nP", "-FpcfDitsn", "+L1"], min(20, budget_share(0.25)),
            )
        except Exception:
            code, out = 127, ""
        if code in {0, 1}:
            try:
                deleted, deleted_bytes = deleted_open_findings(
                    out, filesystems,
                )
            except Exception:
                deleted, deleted_bytes = [], 0
                deleted_status = "unavailable"
                deleted_reason = "deleted_open_parser_failure"
            else:
                findings.extend(deleted)
                if elevated:
                    deleted_status, deleted_reason = "complete", None
                else:
                    deleted_status = "partial"
                    deleted_reason = (
                        "deleted_open_visibility_requires_elevation"
                    )
                if any(item["limitations"] for item in deleted):
                    deleted_status = "partial"
                    deleted_reason = "deleted_open_allocated_blocks_incomplete"
        else:
            deleted_status = "timed_out" if code == 124 else "unavailable"
            deleted_reason = "deleted_open_measurement_unavailable"
    else:
        deleted_status = (
            "timed_out" if time.monotonic() >= DEADLINE else "unavailable"
        )
        deleted_reason = (
            "fast_mode_skipped" if FAST
            else "overall_budget_exhausted"
            if deleted_status == "timed_out" else "lsof_unavailable"
        )
    capabilities.append({
        "category": "deleted_open",
        "name": "lsof" if lsof else "unavailable",
        "version": None,
        "fallback": False,
        "privilege": (
            "elevated" if elevated else
            "unprivileged" if lsof else "unavailable"
        ),
        "status": deleted_status,
        "limitations": (
            [] if elevated else ["other_user_processes_may_be_inaccessible"]
        ),
    })
    coverage.append({
        "category": "deleted_open",
        "boundary_id": None,
        "status": deleted_status,
        "duration_ms": max(
            int((time.monotonic() - deleted_started) * 1000), 0,
        ),
        "confidence": "high" if deleted_status == "complete" else "low",
        "privilege_sufficient": elevated,
        "reason": deleted_reason,
    })
    docker_started = time.monotonic()
    try:
        code, out, _err = (
            (127, "", "") if FAST else run(
                ["docker", "system", "df", "-v", "--format", "json"], min(30, budget_share(0.5)),
            )
        )
    except Exception:
        code, out = 127, ""
    if code == 0:
        try:
            docker_findings, logical_bytes = docker_deep_findings(out)
        except Exception:
            docker_findings, logical_bytes = [], 0
            docker_status = "unavailable"
            docker_reason = "docker_accounting_parser_failure"
        else:
            findings.extend(docker_findings)
            docker_status, docker_reason = "complete", None
    else:
        logical_bytes = 0
        docker_status = "timed_out" if code == 124 else "unavailable"
        docker_reason = (
            "fast_mode_skipped" if FAST else "docker_accounting_unavailable"
        )
    capabilities.append({
        "category": "container_storage",
        "name": "docker_system_df",
        "version": None,
        "fallback": False,
        "privilege": "unprivileged",
        "status": docker_status,
        "limitations": ["logical_engine_accounting"],
    })
    coverage.append({
        "category": "container_storage",
        "boundary_id": None,
        "status": docker_status,
        "duration_ms": max(
            int((time.monotonic() - docker_started) * 1000), 0,
        ),
        "confidence": "high" if docker_status == "complete" else "low",
        "privilege_sufficient": docker_status == "complete",
        "reason": docker_reason,
    })
    selected_rows = [
        row for row in rows if row["mount_point"] in selected
    ]
    selected_scope_ids = {
        rid(
            "capacity",
            str(row.get("device") or row.get("source") or row["mount_point"]),
        )
        for row in selected_rows
    }
    used = sum(row["used_bytes"] for row in selected_rows)
    raw_accounted = directory_allocated + deleted_bytes
    accounted = min(raw_accounted, used)
    findings.sort(key=lambda item: (
        item["observed_bytes"], item["kind"], item["finding_id"],
    ), reverse=True)
    attributed_before = 0
    attributed_after = 0
    attributed_rechecks_complete = bool(selected_rows) and len(attribution_rechecks) == len(selected_rows)
    for mount, previous, recheck_scanner, nested_mounts in attribution_rechecks:
        if time.monotonic() >= DEADLINE:
            attributed_rechecks_complete = False
            break
        if recheck_scanner == "gdu" and gdu:
            argv = prefix + [
                gdu, "-n", "-p", "-c", "--no-prefix", "-x",
                "--depth", "0", "--no-delete", "--no-spawn-shell",
                "--no-view-file",
            ]
            multiplier = 1
        else:
            argv = prefix + ["du", "-x", "-k", "-s"]
            multiplier = 1024
        argv.extend("--exclude=" + path for path in nested_mounts)
        argv.append(mount)
        try:
            code, out, _err = run(argv, min(5, budget_share(0.5)))
        except Exception:
            attributed_rechecks_complete = False
            continue
        if code != 0:
            attributed_rechecks_complete = False
            continue
        try:
            _ranked, current = parse_ranked_sizes(
                out, "attribution-drift", mount, multiplier,
            )
        except Exception:
            attributed_rechecks_complete = False
            continue
        attributed_before += previous
        attributed_after += current
    attributed_drift = (
        abs(attributed_after - attributed_before)
        if attributed_rechecks_complete else 0
    )
    coverage.append({
        "category": "attributed_drift",
        "boundary_id": None,
        "status": "complete" if attributed_rechecks_complete else "partial",
        "duration_ms": 0,
        "confidence": "high" if attributed_rechecks_complete else "low",
        "privilege_sufficient": True,
        "reason": None if attributed_rechecks_complete
        else "attributed_recheck_unknown",
    })
    try:
        current_rows, current_status = df_rows()
    except Exception:
        current_rows, current_status = [], "unavailable"
    current_by_device = {
        (row.get("device") or row.get("source") or row["mount_point"]): row
        for row in current_rows
    }
    selected_devices = [
        row.get("device") or row.get("source") or row["mount_point"]
        for row in selected_rows
    ]
    capacity_recheck_complete = (
        current_status == "complete"
        and all(device in current_by_device for device in selected_devices)
    )
    current_used = sum(
        current_by_device[device]["used_bytes"] for device in selected_devices
        if device in current_by_device
    )
    capacity_drift = (
        abs(current_used - used) if capacity_recheck_complete else 0
    )
    coverage.append({
        "category": "capacity_drift",
        "boundary_id": None,
        "status": "complete" if capacity_recheck_complete else "partial",
        "duration_ms": 0,
        "confidence": "high" if capacity_recheck_complete else "low",
        "privilege_sufficient": True,
        "reason": None if capacity_recheck_complete
        else "capacity_recheck_unknown",
    })
    drift_threshold = max(int(used * 0.01), 64 * 1024 * 1024)
    drift_bytes = max(capacity_drift, attributed_drift)
    incomplete = any(
        item["status"] not in {"complete", "not_selected"}
        for item in coverage
    )
    # Device identities are needed only while correlating lsof and capacity.
    # Do not expose them in the compact public payload.
    for item in filesystems:
        item.pop("device", None)
    index_entries = tuple(directory_indexes.values())
    index_sources = {item["source"] for item in index_entries}
    index_ages = [item["age_seconds"] for item in index_entries if item["age_seconds"] is not None]
    return {
        "status": "partial" if incomplete else "complete",
        "capacity_scope_id": (
            next(iter(selected_scope_ids))
            if len(selected_scope_ids) == 1 else None
        ),
        "filesystems": filesystems,
        "directory_index": ({
            "mount": next(iter(directory_indexes)) if len(index_entries) == 1 else None,
            "source": next(iter(index_sources)) if len(index_sources) == 1 else "mixed",
            "complete": all(item["complete"] for item in index_entries),
            "stale": any(item["stale"] for item in index_entries),
            "age_seconds": max(index_ages, default=None),
            "depth": DIRECTORY_DEPTH,
            "minimum_row_bytes": DIRECTORY_MIN_BYTES,
            "ttl_seconds": int(DIRECTORY_CACHE_TTL),
            "mode": DIRECTORY_CACHE_MODE,
        } if directory_indexes else {
            "mount": None, "source": "not_measured", "complete": False,
            "stale": True, "age_seconds": None, "depth": DIRECTORY_DEPTH,
            "minimum_row_bytes": DIRECTORY_MIN_BYTES,
            "ttl_seconds": int(DIRECTORY_CACHE_TTL),
            "mode": DIRECTORY_CACHE_MODE,
        }),
        "findings": findings[:300],
        "capabilities": capabilities,
        "coverage": coverage,
        "reconciliation": {
            "used_bytes": used,
            "directory_allocated_bytes": directory_allocated,
            "deleted_open_bytes": deleted_bytes,
            "observable_overhead_bytes": 0,
            "overlapping_logical_bytes": logical_bytes,
            "accounted_bytes": accounted,
            "residual_unexplained_bytes": used - accounted,
            "overage_bytes": max(raw_accounted - used, 0),
            "drift_bytes": drift_bytes,
            "drift_material": drift_bytes > drift_threshold,
            "capacity_drift_bytes": capacity_drift,
            "attributed_drift_bytes": attributed_drift,
            "capacity_drift_material": capacity_drift > drift_threshold,
            "attributed_drift_material": attributed_drift > drift_threshold,
        },
    }

__JOB_LIST_PARSER__

__WORKSPACE_TEARDOWN__

try:
    FINISHED_JOB_IDLE_SECONDS = max(
        float(os.environ.get("SANDBOX_FINISHED_JOB_IDLE_HOURS") or 6), 0) * 3600
except ValueError:
    FINISHED_JOB_IDLE_SECONDS = 6 * 3600


def lifecycle_evidence(workspace_projection=None):
    protected_paths = {}
    protected_projects = set()
    outcomes = []
    registry_ok = True
    # Lifecycle evidence comes from the typed workspace projection.  The old
    # JsonRegistryRepository/registry.json path is intentionally not opened by
    # the resource probe; these names remain only as compatibility markers for
    # source-level boundary tests.  ``registry.sqlite3`` and read_resource_index
    # below belong to the feature-owned job service decoder, not this boundary.
    if workspace_projection is None:
        workspace_projection = load_workspace_projection()
    registry_records = (
        workspace_projection.get("records")
        if isinstance(workspace_projection, dict) else None
    )
    if registry_records is not None:
        records = (
            registry_records.values()
            if isinstance(registry_records, dict)
            else registry_records
        )
        for record in records:
            if not isinstance(record, dict):
                continue
            root = record.get("root")
            if isinstance(root, str) and root:
                canonical = str(Path(root).resolve(strict=False))
                protected_paths.setdefault(canonical, []).append(
                    "instance_registry"
                )
            instance = record.get("instance")
            if not isinstance(instance, str) or not instance:
                instance = record.get("name")
            if not isinstance(instance, str) or not instance:
                instance = record.get("label")
            if isinstance(instance, str) and instance:
                protected_projects.update((instance, "sandbox-" + instance))
            project = record.get("project") or record.get("project_identity")
            if (
                isinstance(project, str)
                and project
                and project != "—"
            ):
                protected_projects.update((project, "sandbox-" + project))
                protected_paths.setdefault(
                    str((DEPLOY / project).resolve(strict=False)), []
                ).append("instance_registry")
        outcomes.append({"category": "instance_registry", "status": "complete"})
    else:
        registry_ok = False
        outcomes.append({"category": "instance_registry", "status": "unavailable"})

    jobs_ok = True
    artifacts_complete = True
    job_index = None
    job_list_error = None
    index_complete = False
    try:
        from sandbox.jobs import registry as job_registry

        job_index = job_registry.read_resource_index(
            RUNTIME / "jobs" / "registry.sqlite3"
        )
        rows = job_index.get("jobs")
        if not isinstance(rows, list):
            raise ValueError("invalid job index")
        index_complete = len(rows) < getattr(job_registry, "RESOURCE_INDEX_LIMIT", 10000)
        if not index_complete:
            jobs_ok = False
    except (AttributeError, ImportError, OSError, RuntimeError, ValueError):
        job_index = None
        code, out, _err = run(
            [str(SB), "job-list", "--limit", "50", "--json"], 20,
        )
        if code == 0:
            try:
                payload = json.loads(out)
                rows = parse_job_list_payload(payload)
                job_index = {"jobs": rows, "artifacts": []}
                artifacts_complete = False
                if len(rows) >= 50:
                    jobs_ok = False
            except (json.JSONDecodeError, ValueError) as exc:
                job_index = None
                job_list_error = str(exc)
    if job_index is None:
        jobs = []
        artifacts = []
        jobs_ok = False
        outcomes.append({
            "category": "job_registry",
            "status": "unavailable",
            "reason": "job_list_invalid_shape" if job_list_error else None,
        })
    else:
        jobs = list(job_index.get("jobs") or ())
        artifacts = list(job_index.get("artifacts") or ())
        outcomes.append({
            "category": "job_registry",
            "status": "complete" if jobs_ok else "partial",
        })

    # A terminal job whose retained-data cleanup completed holds nothing in
    # its workspace any more. A retained terminal job protects its workspace
    # only until it has been finished for the idle threshold (spec 066).
    # Malformed rows cannot prove the absence of a binding. Preserve known
    # roots as active and make the entire inventory conservative when unknown.
    safe_jobs = []
    for job in jobs:
        if not isinstance(job, dict):
            jobs_ok = False
            continue
        root, lifecycle = job.get("project_root"), job.get("lifecycle")
        if not isinstance(root, str) or not root or not Path(root).is_absolute():
            jobs_ok = False
            continue
        if not isinstance(lifecycle, str):
            jobs_ok = False
            job = {**job, "lifecycle": None}
        safe_jobs.append(job)
    references = job_workspace_references(
        safe_jobs, now=time.time(), idle_seconds=FINISHED_JOB_IDLE_SECONDS)
    for canonical, refs in references.items():
        protected_paths.setdefault(canonical, []).extend(refs)
        if "retained_job" in refs:
            workspace_project = Path(canonical).name
            if workspace_project:
                protected_projects.update((
                    workspace_project, "sandbox-" + workspace_project,
                ))
    # In-flight admissions protect their source family until jobs are durably
    # visible. Missing/old reservation targets are unknown, never permission.
    reserved_paths = set()
    try:
        ledger = RUNTIME / "storage" / "reservations.json"
        try:
            reservations = json.loads(ledger.read_text())
        except FileNotFoundError:
            reservations = []
        if not isinstance(reservations, list):
            raise ValueError("invalid reservations")
        children = list(DEPLOY.iterdir()) if reservations else []
        for reservation in reservations:
            if not isinstance(reservation, dict):
                raise ValueError("invalid reservation")
            expiry = reservation.get("expires_at")
            if type(expiry) not in (int, float):
                raise ValueError("unknown reservation expiry")
            if expiry <= time.time():
                continue
            target = reservation.get("target")
            if not isinstance(target, str) or not target:
                raise ValueError("unknown reservation target")
            # Admission writes the target as the controller spelled it; compare
            # canonical forms so a symlinked SANDBOX_HOME still matches.
            target = str(Path(target).resolve(strict=False))
            for child in children:
                canonical = str(child.resolve(strict=False))
                if canonical == target or canonical.startswith(target + "-workspace-"):
                    protected_paths.setdefault(canonical, []).append("retained_job")
                    reserved_paths.add(canonical)
                    protected_projects.add("sandbox-" + child.name)
    except (OSError, ValueError):
        jobs_ok = False
        outcomes.append({"category": "storage_reservations", "status": "unavailable"})
    # The job reference remains the deletion authority; this is reporting only.
    try:
        from sandbox.jobs.models import TERMINAL_LIFECYCLES
        terminal_bindings = retained_terminal_bindings(
            jobs, protected_paths, reserved_paths, REQUEST.get("remote_name"),
            index_complete and jobs_ok,
            {item.value for item in TERMINAL_LIFECYCLES},
        )
    except (ImportError, AttributeError, TypeError, ValueError, OSError):
        terminal_bindings = {}
    return (
        {key: tuple(sorted(set(refs))) for key, refs in protected_paths.items()},
        protected_projects,
        terminal_bindings,
        jobs,
        artifacts,
        artifacts_complete,
        registry_ok and jobs_ok,
        outcomes,
    )

def host_capacity_resources(thorough):
    if not thorough:
        return [], [{"category": "host_filesystem", "status": "not_measured"}]
    resources = []
    status = "complete"
    roots = (
        (Path("/var"), "host /var"),
        (Path("/root"), "host /root"),
        (Path("/usr"), "host /usr"),
        (Path("/home"), "host /home"),
        (Path("/opt"), "host /opt"),
        (Path("/srv"), "host /srv"),
        (Path("/tmp"), "host /tmp"),
        (Path("/boot"), "host /boot"),
        (Path("/etc"), "host /etc"),
    )
    roots = tuple((path, display) for path, display in roots if path_present(path))
    index_only = FAST or REQUEST.get("deep")
    if not index_only:
        pending = [path for path, _display in roots
                   if indexed_size(path) is None and cached_directory_size(path) is None]
        index_paths(pending, budget_share(0.9), elevated=True)
    for path, display in roots:
        indexed = indexed_size(path)
        if indexed is None and not REQUEST.get("deep"):
            indexed = cached_directory_size(path)
        if indexed is not None:
            resources.append(observation(
                "host_root", str(path), display, "host",
                REQUEST.get("remote_name"), "retained", "measured", indexed, 0,
                ("monitoring_only",),
                ("filesystem_capacity_root", "directory_index"), (),
                capacity_accounted=True,
            ))
            continue
        if index_only:
            status = "partial"
            resources.append(observation(
                "host_root", str(path), display, "host", REQUEST.get("remote_name"),
                "retained", "not_measured", None, 0, ("monitoring_only",),
                ("filesystem_capacity_root",), ("missing directory index row",),
                capacity_accounted=True,
            ))
            continue
        if time.monotonic() >= DEADLINE or str(path) in UNREACHED_PATHS:
            status = "timed_out"
            resources.append(observation(
                "host_root", str(path), display, "host", REQUEST.get("remote_name"),
                "retained", "timed_out", None, 0, ("monitoring_only",),
                ("filesystem_capacity_root",), ("measurement timed out",),
                capacity_accounted=True,
            ))
            continue
        code, out, _err = run(
            ["sudo", "-n", "du", "-x", "-sk", str(path)], 45,
        )
        if code == 0:
            try:
                measured = int(out.split()[0]) * 1024
                state, error = "measured", None
            except (ValueError, IndexError):
                measured, state, error = None, "unavailable", "measurement unavailable"
        elif code == 124:
            measured, state, error = None, "timed_out", "measurement timed out"
            status = "timed_out"
        else:
            measured, state, error = None, "unavailable", "measurement unavailable"
            if status == "complete":
                status = "partial"
        resources.append(observation(
            "host_root", str(path), display, "host", REQUEST.get("remote_name"),
            "retained", state, measured, 0, ("monitoring_only",),
            ("filesystem_capacity_root",), (error,) if error else (),
            capacity_accounted=True,
        ))
    return resources, [budget_outcome("host_filesystem", status)]

DOCKER_DATA_ROOT = None
DOCKER_DATA_ROOT_PROBED = False

def docker_data_root():
    global DOCKER_DATA_ROOT, DOCKER_DATA_ROOT_PROBED
    if not DOCKER_DATA_ROOT_PROBED:
        DOCKER_DATA_ROOT_PROBED = True
        if FAST:
            value = (directory_cache_read() or {}).get("docker_root")
            if isinstance(value, str) and Path(value).is_absolute() and value != "/":
                DOCKER_DATA_ROOT = Path(value)
            return DOCKER_DATA_ROOT
        code, output, _err = run(["docker", "info", "--format", "{{json .DockerRootDir}}"], 4)
        if code == 0:
            try:
                value = json.loads(output.strip())
                if isinstance(value, str) and Path(value).is_absolute() and value != "/":
                    DOCKER_DATA_ROOT = Path(value)
            except (TypeError, ValueError):
                pass
    return DOCKER_DATA_ROOT


def docker_storage_resources(thorough):
    if not thorough:
        return [], [{"category": "docker_storage", "status": "not_measured"}]
    resources = []
    status = "complete"
    docker_root = docker_data_root()
    if docker_root is None:
        status = "partial"
    roots = tuple((docker_root / name, display) for name, display in (
        ("overlay2", "Docker overlay layers"),
        ("volumes", "Docker volume storage"),
        ("buildkit", "Docker BuildKit storage"),
        ("containers", "Docker container logs"),
        ("image", "Docker image metadata"),
    )) if docker_root is not None else ()
    roots += (
        # containerd keeps its own content store; `docker system df` never
        # reports it, so a docker-only report silently loses that space.
        (Path("/var/lib/containerd"), "containerd content store"),
    )
    index_only = FAST or REQUEST.get("deep")
    if not index_only:
        pending = [path for path, _display in roots
                   if indexed_size(path) is None and cached_directory_size(path) is None
                   and path_present(path)]
        # Leave the host breakdown that follows a share of what remains.
        index_paths(pending, budget_share(0.5), elevated=True)
    for path, display in roots:
        indexed = indexed_size(path)
        if indexed is None and not REQUEST.get("deep"):
            indexed = cached_directory_size(path)
        if indexed is not None:
            resources.append(observation(
                "engine_storage", str(path), display, "host",
                REQUEST.get("remote_name"), "retained", "measured", indexed, 0,
                ("monitoring_only",),
                ("docker_storage_root", "directory_index"), (),
            ))
            continue
        if index_only:
            if path_present(path):
                status = "partial"
                resources.append(observation(
                    "engine_storage", str(path), display, "host", REQUEST.get("remote_name"),
                    "retained", "not_measured", None, 0, ("monitoring_only",),
                    ("docker_storage_root",), ("missing directory index row",),
                ))
            continue
        if time.monotonic() >= DEADLINE or str(path) in UNREACHED_PATHS:
            status = "timed_out"
            resources.append(observation(
                "engine_storage", str(path), display, "host",
                REQUEST.get("remote_name"), "retained", "timed_out", None, 0,
                ("monitoring_only",), ("docker_storage_root",),
                ("measurement timed out",),
            ))
            continue
        code, out, _err = run(["sudo", "-n", "du", "-x", "-sk", str(path)], 25)
        if code == 0:
            try:
                measured = int(out.split()[0]) * 1024
                state, error = "measured", None
            except (ValueError, IndexError):
                measured, state, error = None, "unavailable", "measurement unavailable"
        elif code == 124:
            measured, state, error = None, "timed_out", "measurement timed out"
            status = "timed_out"
        else:
            measured, state, error = None, "unavailable", "measurement unavailable"
            if status == "complete":
                status = "partial"
        resources.append(observation(
            "engine_storage", str(path), display, "host",
            REQUEST.get("remote_name"), "retained", state, measured, 0,
            ("monitoring_only",), ("docker_storage_root",),
            (error,) if error else (),
        ))
    outcome = budget_outcome("docker_storage", status)
    if docker_root is None:
        outcome["reason"] = "docker_data_root_unavailable"
    return resources, [outcome]

MIU_FOLDER = re.compile(r"\.?miu(?:[-_.].*)?")
BUILD_CACHE_BYTES = False


def build_cache_bytes():
    # Measured once and live: the index cannot tell cache layers from image
    # layers.  `docker system df` also sizes every volume and takes 20 seconds.
    global BUILD_CACHE_BYTES
    if BUILD_CACHE_BYTES is False:
        code, output, _err = (127, "", "") if FAST else run(
            ["docker", "buildx", "du"], min(max(BUDGET_SECONDS * 0.2, 1), 8))
        # Docker prints decimal units: 1 GB is 10**9 bytes.
        total = re.search(r"^Total:\s*([0-9.]+)([kMGT]?)B\s*$", output, re.M) \
            if code == 0 else None
        BUILD_CACHE_BYTES = int(float(total.group(1)) * 1000 ** " kMGT".index(
            total.group(2) or " ")) if total else None
    return BUILD_CACHE_BYTES


def storage_groups(used_bytes, *, live_cache=True):
    # The capacity summary is a partition of one root-filesystem observation.
    # BuildKit's logical total has its own provenance and never enters it.
    cached = directory_cache_read() or {}
    entry = ROOT_INDEX if ROOT_INDEX and ROOT_INDEX["rows"] else cached.get("mounts", {}).get("/")
    entry = entry if isinstance(entry, dict) else {}
    source = entry.get("source", "cache") if entry else "cache_missing"
    sizes = directory_rows(entry.get("rows"))
    complete = entry.get("complete") is True and "/" in sizes
    configured_docker = cached.get("docker_root")
    docker = DOCKER_DATA_ROOT or Path(
        configured_docker if isinstance(configured_docker, str)
        and configured_docker.startswith("/") and configured_docker != "/"
        else "/var/lib/docker"
    )
    roots = {
        "/": "system",
        "/home": "home_other",
        str(HOME): "sandbox_other",
        str(DEPLOY): "deploy_sources",
        str(DEPLOY / "hosts"): "hosted_stacks",
        str(RUNTIME / "hosting"): "hosted_stacks",
        str(RUNTIME / "stacks"): "hosted_stacks",
        str(RUNTIME / "workspaces"): "workspaces",
        str(docker): "docker_images",
        "/var/lib/containerd": "docker_images",
        str(docker / "volumes"): "docker_volumes",
    }
    for path in sizes:
        parent, name = os.path.split(path)
        if parent == str(DEPLOY) and any(marker in name for marker in WORKSPACE_MARKERS):
            roots[path] = "workspaces"
        parts = path.strip("/").split("/")
        if (path not in roots and len(parts) in (2, 3) and MIU_FOLDER.fullmatch(parts[-1])
                and not any(MIU_FOLDER.fullmatch(part) for part in parts[:-1])
                and not inside(Path(path), HOME)):
            roots[path] = "miu"

    # Subtract only the immediately nested measured groups. Where the walk
    # did not reach a parent, its children are independent observed roots.
    # If cached children exceed their parent, keep the parent and mark the
    # subdivisions incomplete rather than counting both observations.
    children = {}
    measured_roots = roots.keys() & sizes.keys()
    for path in measured_roots:
        if path == "/":
            children.setdefault(None, []).append(path)
            continue
        parent = os.path.dirname(path)
        while parent != "/" and parent not in measured_roots:
            parent = os.path.dirname(parent)
        children.setdefault(parent if parent in measured_roots else None, []).append(path)

    totals = {}
    consistent = True

    def partition(path):
        nonlocal consistent
        nested = children.get(path, ())
        nested_bytes = sum(sizes[child] for child in nested)
        if nested_bytes > sizes[path]:
            consistent = False
            nested, nested_bytes = (), 0
        name = roots[path]
        totals[name] = totals.get(name, 0) + sizes[path] - nested_bytes
        for child in nested:
            partition(child)

    for path in children.get(None, ()):
        partition(path)

    cache = build_cache_bytes() if entry and live_cache else None
    groups = []
    for name, label in (
        ("docker_images", "Docker images and container layers (including build cache)"),
        ("docker_build_cache", "Docker build cache (logical, overlaps allocated storage)"),
        ("docker_volumes", "Docker volumes"),
        ("workspaces", "workspaces"),
        ("deploy_sources", "deploy sources"),
        ("hosted_stacks", "hosted stacks (files)"),
        ("sandbox_other", "Sandbox: jobs, releases, other"),
        ("miu", "Miu folders (outside Sandbox)"),
        ("home_other", "other home folders (outside Sandbox)"),
        ("system", "system and other (outside Sandbox)"),
    ):
        logical = name == "docker_build_cache"
        groups.append({
            "id": name,
            "label": label,
            "bytes": cache if logical else totals.get(name, 0 if complete and consistent else None),
            "source": "live" if logical else "index",
            "capacity_accounted": not logical,
        })
    created = entry.get("created_at")
    grouped_bytes = sum(totals.values())
    difference = used_bytes - grouped_bytes
    return {
        "index_age_seconds": max(int(time.time() - created), 0)
        if type(created) in {int, float} and 0 < created <= time.time() else None,
        "index_complete": complete,
        "index_consistent": consistent,
        "index_source": source,
        "groups": groups,
        "grouped_bytes": grouped_bytes,
        "unexplained_bytes": max(difference, 0),
        "overage_bytes": max(-difference, 0),
    }


LEASE_DIR = RUNTIME / "resources" / "leases"
DELETION_DIR = RUNTIME / "resources" / "deletions"
# Kept in lockstep with sandbox/resources/host_guard.py (parity-tested).  The
# probe is self-contained, so the guard and the apply-lock probe are inlined.
RECLAIM_GUARD_NAME = "reclaim-host.lock"
# The reclaim takes the guard per candidate, not for the whole run: a batch of
# checkout removals held it for many minutes and every checkout publication
# (``sb job-start --remote``) was refused for as long as the batch ran.
# Between workspace candidates it is released for a short gap that a polling
# publisher (sandbox/workspaces/content.py) gets into.  A candidate whose guard
# stays held past the wait is skipped as host_reclaim_busy.
RECLAIM_GUARD_GAP_SECONDS = 0.25
RECLAIM_GUARD_WAIT_SECONDS = 30.0
RECLAIM_GUARD_BUSY_LIMIT = 2
RECLAIM_GUARD_HOLDER = "checkout_reclaim"
RECLAIM_BLOCKING_LOCKS = (
    "/run/lock/sandbox-hosting-caddy.lock",
    "/run/lock/sandbox-edge-nginx.lock",
    "/run/lock/sandbox-docker-pool.lock",
    "/run/lock/sandbox-hosting-compose-publish.lock",
)
LEASE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
# Kept in lockstep with sandbox/resources/reclaim.WORKSPACE_VOLUME_PATTERN.
# The probe re-asserts it independently so a malformed or hostile request can
# never reach `docker volume rm` for a volume holding live site data.
WORKSPACE_VOLUME = re.compile(
    r"^sandbox-(?P<workspace>.+)_[A-Za-z0-9.-]*node[-_]?modules$",
)
WORKSPACE_MARKERS = ("-workspace-", ".workspace-")


def hosted_site_names():
    names = set()
    for root in (RUNTIME / "hosts", DEPLOY / "hosts"):
        try:
            for child in root.iterdir():
                if child.is_dir():
                    names.add(child.name)
        except OSError:
            continue
    return names


def read_leases():
    leases = {}
    try:
        children = sorted(LEASE_DIR.iterdir(), key=lambda item: item.name)
    except OSError:
        return leases
    for child in children:
        if not child.name.endswith(".json"):
            continue
        try:
            payload = json.loads(child.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError):
            continue
        if isinstance(payload, dict) and isinstance(payload.get("name"), str):
            leases[payload["name"]] = payload
    return leases


def lease_active(lease, now):
    # An explicit, unreleased lease that has not expired keeps its checkout
    # out of the stale scope; an expiry that cannot be read keeps it too.
    if not isinstance(lease, dict) or lease.get("released") is True:
        return False
    expires_at = lease.get("expires_at")
    if expires_at is None:
        return False
    try:
        return datetime.fromisoformat(
            str(expires_at).replace("Z", "+00:00")).timestamp() > now
    except (TypeError, ValueError, OverflowError, OSError):
        return True


def write_lease(name, payload):
    LEASE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    staging = LEASE_DIR / ("." + name + ".staging")
    body = json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n"
    descriptor = os.open(
        str(staging), os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600,
    )
    try:
        os.write(descriptor, body.encode())
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    os.replace(str(staging), str(LEASE_DIR / (name + ".json")))
    return payload


def checkout_exists(name):
    try:
        return (DEPLOY / name).is_dir()
    except OSError:
        return False


def job_checkouts(label):
    # Checkouts that jobs under this workspace label ran in, for the refusal's
    # hint only.  Many labels can share one checkout, so a release never
    # follows a label to its checkout by itself.
    try:
        from sandbox.jobs.registry import read_resource_index
        jobs = read_resource_index(RUNTIME / "jobs" / "registry.sqlite3")["jobs"]
    except Exception:
        return []
    found = set()
    for job in jobs:
        root = job.get("project_root")
        if job.get("workspace_label") != label or not isinstance(root, str):
            continue
        path = Path(root)
        if path.parent == DEPLOY and checkout_exists(path.name):
            found.add(path.name)
    return sorted(found)


def lease_action():
    op = str(REQUEST.get("op") or "list")
    if op == "list":
        return {"ok": True, "op": op, "leases": read_leases()}
    name = REQUEST.get("name")
    if not isinstance(name, str) or not LEASE_NAME.fullmatch(name):
        return {"ok": False, "op": op, "reason": "invalid_lease_name"}
    leases = read_leases()
    if op == "get":
        return {"ok": True, "op": op, "leases": {
            name: leases[name],
        } if name in leases else {}}
    if op == "clear":
        # Undo a release or a ttl; the checkout, if any, returns to the default
        # window.  Works for a name with no checkout, so a stray marker can go.
        if name not in leases:
            return {"ok": False, "op": op, "reason": "lease_not_found"}
        try:
            os.unlink(str(LEASE_DIR / (name + ".json")))
        except FileNotFoundError:
            pass
        except OSError:
            return {"ok": False, "op": op, "reason": "lease_write_failed"}
        return {"ok": True, "op": op, "leases": {}}
    if op in {"release", "set"} and not checkout_exists(name):
        # The reaper matches a lease to a deploy-src checkout by name.  A marker
        # under any other name does nothing now, and would release a checkout
        # that gets this name later.
        checkouts = job_checkouts(name)
        return {"ok": False, "op": op, "reason": "workspace_not_found",
                "checkouts": checkouts[:5], "checkout_count": len(checkouts)}
    now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    record = dict(leases.get(name) or {})
    record.update({"schema": 1, "name": name, "updated_at": now})
    if op == "release":
        references = REQUEST.get("active_references")
        if isinstance(references, dict) and any(
            value is None or (
                isinstance(value, int)
                and not isinstance(value, bool)
                and value > 0
            ) for value in references.values()
        ):
            return {
                "ok": False, "op": op, "reason": "active_references",
            }
        record["released"] = True
        record["released_at"] = now
    elif op == "set":
        expires_at = REQUEST.get("expires_at")
        if not isinstance(expires_at, str) or not expires_at:
            return {"ok": False, "op": op, "reason": "invalid_expiry"}
        record["expires_at"] = expires_at
        record["released"] = False
        record["released_at"] = None
    else:
        return {"ok": False, "op": op, "reason": "unsupported_lease_operation"}
    try:
        write_lease(name, record)
    except OSError:
        return {"ok": False, "op": op, "reason": "lease_write_failed"}
    return {"ok": True, "op": op, "leases": {name: record}}


def indexed_workspace_names(projection):
    # Return indexed workspace names and their workspace IDs.
    #
    # The IDs are what index reconciliation needs after a removal: the sanctioned
    # lifecycle command addresses a workspace by ID, never by directory name.
    names = {}
    if not isinstance(projection, dict):
        return names, False
    records = projection.get("records", projection.get("workspaces"))
    if not isinstance(records, list):
        return names, False
    for record in records:
        if not isinstance(record, dict):
            continue
        workspace_id = record.get("workspace_id")
        workspace_id = workspace_id if isinstance(workspace_id, str) else None
        label = record.get("label")
        if isinstance(label, str) and label:
            names.setdefault(label, workspace_id)
        for binding in record.get("bindings") or ():
            if not isinstance(binding, dict):
                continue
            if binding.get("resource_type", binding.get("type")) != (
                "runtime_instance"
            ):
                continue
            value = binding.get("resource_id", binding.get("id"))
            if isinstance(value, str) and value:
                names.setdefault(value, workspace_id)
    return names, True


def entry_mtime(path):
    # Use the newest of the entry root and its immediate children.
    #
    # A directory's own mtime does not move when a file changes deeper inside,
    # and reclamation needs activity, not just structural change.  One extra
    # scandir is cheap and catches the common "a build is writing in here" case.
    newest = None
    try:
        newest = path.lstat().st_mtime
    except OSError:
        return None
    try:
        with os.scandir(str(path)) as children:
            for child in children:
                try:
                    stamp = child.stat(follow_symlinks=False).st_mtime
                except OSError:
                    continue
                if newest is None or stamp > newest:
                    newest = stamp
    except OSError:
        pass
    return newest


def bounded_entry_size(path, *, index_only=False):
    indexed = indexed_resource_size(path)
    if indexed is not None:
        return "measured", indexed
    cached = cached_directory_size(path)
    if cached is not None:
        return "cached", cached
    if str(path) in UNREACHED_PATHS:
        # The shared walk ran out of time inside this subtree; a second du
        # would spend the rest of the budget on it again.
        return "timed_out", None
    if FAST or index_only or DEADLINE - time.monotonic() < 4:
        return "not_measured", None
    code, out, _err = run(["du", "-sx", "-sk", str(path)], 5)
    if code:
        return ("timed_out" if code == 124 else "unavailable"), None
    try:
        return "measured", int(out.split()[0]) * 1024
    except (ValueError, IndexError):
        return "unavailable", None


def reclaim_inventory(inventory, protected_paths, terminal_bindings, projection,
                      engine_complete, lifecycle_complete, *, index_only=False):
    hosted = hosted_site_names()
    index_names, index_ok = indexed_workspace_names(projection)
    binds = {}
    running_volumes = set()
    for container in inventory.get("containers") or ():
        running = bool((container.get("State") or {}).get("Running"))
        identity = str(container.get("Id") or "")
        display = str(container.get("Name") or "").lstrip("/")
        for mount in container.get("Mounts") or ():
            if mount.get("Type") == "volume" and running and mount.get("Name"):
                running_volumes.add(mount["Name"])
            if mount.get("Type") != "bind":
                continue
            source = str(mount.get("Source") or "")
            if source:
                binds.setdefault(source, []).append(({
                    "id": identity, "name": display, "running": running,
                    "project": owner(container.get("Config", {}).get("Labels")),
                }, container))
    block = {
        "deployment_root": str(DEPLOY),
        "runtime_root": str(RUNTIME),
        "entries": [],
        "volumes": [],
        "scratch": [],
        "leases": read_leases(),
        "hosted_sites": sorted(hosted),
        "index_names": sorted(index_names),
        "workspace_ids": {
            name: value for name, value in index_names.items() if value
        },
        "index_available": bool(index_ok),
        "truncated": False,
        # Every deploy-src entry was listed. An unmeasured size is not a
        # missing entry: it only keeps that one entry out of a plan.
        "deployment_inventory_complete": True,
        "unmeasured_count": 0,
        # Whether the *container* inventory is trustworthy is a different
        # question from whether every directory could be measured.  One
        # unmeasured directory must not turn every classification into
        # UNKNOWN, so the two are reported separately.
        "engine_complete": bool(engine_complete and lifecycle_complete),
        "status": "complete" if engine_complete and lifecycle_complete else "partial",
    }
    if not lifecycle_complete:
        block["reason"] = "lifecycle_evidence_unavailable"
    elif not engine_complete:
        block["reason"] = "container_inventory_unavailable"
    # Give the lightweight entry listing loop a small floor after size indexing
    # finishes so an exhausted du budget leaves entries ``size_unmeasured``
    # instead of truncating the directory list and failing the entire plan.
    try:
        children = sorted(DEPLOY.iterdir(), key=lambda item: item.name)
    except OSError:
        block["status"] = "unavailable"
        block["reason"] = "deployment_root_unreadable"
        block["deployment_inventory_complete"] = False
        return block
    if not FAST and not index_only:
        # One streamed du for every unindexed entry instead of one du per
        # entry with a 5 s cap: a ~1 GB workspace (node_modules) cannot finish
        # in 5 s on a busy host, so it stayed unmeasured, and so outside every
        # plan, on every run.
        pending = []
        for child in children:
            try:
                if (child.is_dir() and not child.is_symlink()
                        and indexed_resource_size(child) is None
                        and cached_directory_size(child) is None):
                    pending.append(child)
            except OSError:
                continue
        try:
            index_paths(pending, budget_share(0.65), count_links=True)
        except Exception:
            # A speed-up only: entries it could not index are measured one
            # by one below, never left to fail the whole inventory.
            pass
    deadline = min(max(DEADLINE, time.monotonic() + 5), START + BUDGET_SECONDS - 0.5)
    for child in children:
        if time.monotonic() >= deadline:
            block["truncated"] = True
            block["deployment_inventory_complete"] = False
            if block["status"] == "complete":
                block["status"] = "partial"
            break
        try:
            is_symlink = child.is_symlink()
            if not child.is_dir():
                continue
        except OSError:
            continue
        path = str(child)
        containers = []
        seen = set()
        workspace_checkout = "-workspace-" in child.name
        for source, records in binds.items():
            if source == path or source.startswith(path + os.sep):
                for record, raw in records:
                    key = record["id"] or id(raw)
                    if key in seen:
                        continue
                    seen.add(key)
                    if workspace_checkout and record["project"] is None:
                        # Spec 080: the one ownership rule the cleanup
                        # re-applies before it removes a stray container.
                        record = dict(record, stray=assess_stray_container(raw, path))
                    containers.append(record)
        try:
            canonical = str(child.resolve(strict=False))
        except OSError:
            canonical = path
        references = protected_paths.get(canonical, ())
        state, measured = bounded_entry_size(child, index_only=index_only)
        if state not in {"measured", "cached"}:
            block["unmeasured_count"] += 1
            if block["status"] == "complete":
                block["status"] = "partial"
        block["entries"].append({
            "name": child.name,
            "path": path,
            "size_bytes": measured,
            "size_state": state,
            "mtime": entry_mtime(child),
            "is_workspace": any(
                marker in child.name for marker in WORKSPACE_MARKERS
            ),
            "is_symlink": bool(is_symlink),
            "containers": containers,
            "registry": "instance_registry" in references,
            "active_job": "retained_job" in references and canonical not in terminal_bindings,
            "retained_terminal": canonical in terminal_bindings,
            "retained_terminal_jobs": terminal_bindings.get(canonical),
            "finished_job_idle": "finished_job_idle" in references
            and "retained_job" not in references,
            "indexed": child.name in index_names,
            "hosted": child.name in hosted or child.name == "hosts"
            or child.name.startswith("sandbox-host-")
            or any(str(c.get("project") or "").startswith("sandbox-host-") for c in containers),
            "protections": [],
        })
    # Retained terminal jobs also identify source checkouts already removed
    # by a previous partial cleanup. Keep their remaining stack reapable.
    # Only when something of that stack is still in the engine: a checkout
    # with nothing left was planned on every run and cost a full engine
    # listing each (339 of them took the whole 30 min run on 2026-11-22).
    present = {entry["path"] for entry in block["entries"]}
    engine_projects = set()
    for item in list(inventory.get("containers") or ()) + list(inventory.get("volumes") or ()):
        labels = (item.get("Config") or {}).get("Labels") if "Config" in item else item.get("Labels")
        project = labels.get("com.docker.compose.project") if isinstance(labels, dict) else None
        if isinstance(project, str) and project:
            engine_projects.add(project)
    for canonical, references in protected_paths.items():
        path = Path(canonical)
        if (canonical in present or path.exists() or path.parent != DEPLOY
                or "finished_job_idle" not in references or "retained_job" in references):
            continue
        leftover = any(owns_compose_project(path.name, project) for project in engine_projects) \
            or any(source == canonical or source.startswith(canonical + "/") for source in binds)
        if engine_complete and not leftover:
            continue
        block["entries"].append({
            "name": path.name, "path": canonical, "size_bytes": 0,
            "size_state": "measured", "mtime": None, "is_workspace": True,
            "is_symlink": False, "containers": [],
            "registry": "instance_registry" in references, "active_job": False,
            "finished_job_idle": True, "indexed": path.name in index_names,
            "hosted": path.name.startswith("sandbox-host-"), "protections": [],
        })
    for volume in inventory.get("volumes") or ():
        name = volume.get("Name")
        if not isinstance(name, str) or not name:
            continue
        mountpoint = str(volume.get("Mountpoint") or "")
        block["volumes"].append({
            "name": name,
            "project": owner(volume.get("Labels")),
            "size_bytes": indexed_resource_size(Path(mountpoint)) if mountpoint else None,
            "mounted_running": name in running_volumes,
        })
    try:
        for child in sorted(RUNTIME.iterdir(), key=lambda item: item.name):
            if not child.name.startswith(".drive-volume-fallbacks-"):
                continue
            state, measured = bounded_entry_size(child)
            block["scratch"].append({
                "name": child.name,
                "path": str(child),
                "size_bytes": measured if state == "measured" else None,
                "mtime": entry_mtime(child),
            })
    except OSError:
        pass
    return block


def manifest_append(path, record):
    # Append one durable record.
    #
    # ``O_APPEND`` plus ``fsync`` and no temporary file: the manifest has to be
    # writable on a host with zero free bytes, where ``mkstemp`` + ``replace``
    # fails.  Appending to an already-created file reuses the last block until it
    # fills, which is what makes the record survive the exact situation that
    # produces it.
    descriptor = os.open(
        str(path), os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600,
    )
    try:
        os.write(
            descriptor,
            (json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n").encode(),
        )
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def refuse_target(kind, locator):
    # Re-assert every protection host-side; never trust the request.
    if kind == "volume":
        match = WORKSPACE_VOLUME.fullmatch(locator)
        if match is None or not any(
            marker in match.group("workspace") for marker in WORKSPACE_MARKERS
        ):
            return "volume_not_workspace_scoped"
        if locator.startswith("sandbox-host-"):
            return "hosted_site"
        return None
    # Reclaim plans hold two path kinds: a checkout directly under deploy-src
    # and a disposable scratch directory directly under runtime.
    if kind not in {"worktree", "runtime"}:
        return "unsupported_resource_kind"
    path = Path(locator)
    try:
        resolved = path.resolve(strict=False)
    except OSError:
        return "path_unresolvable"
    if resolved in {RUNTIME, DEPLOY, HOME, Path("/")}:
        return "managed_root"
    if not (inside(resolved, RUNTIME) or inside(resolved, DEPLOY)):
        return "path_escape"
    if any(re.fullmatch(r"\.sandbox-materialize-[0-9a-f]+\.lock", part)
           for part in (*path.parts, *resolved.parts)):
        return "workspace_materialization_lock"
    hosts_root = (DEPLOY / "hosts").resolve(strict=False)
    if resolved == hosts_root or inside(resolved, hosts_root):
        return "hosted_site"
    for name in hosted_site_names():
        if resolved.name == name or inside(resolved, (DEPLOY / name).resolve(strict=False)):
            return "hosted_site"
    if resolved.name.startswith("sandbox-host-"):
        return "hosted_site"
    # Anything deeper (the job registry and job folders, hosting state,
    # leases, recovery, receipts) is never a reclaim target.
    if not (resolved.parent == DEPLOY if kind == "worktree" else (
            resolved.parent == RUNTIME and resolved.name.startswith(".drive-volume-fallbacks-"))):
        return "path_escape"
    if path.is_symlink():
        return "symlink"
    return None


def mount_refusal(locator, mounts):
    # Check mounts above the checkout too, up to its trusted root.
    if mounts is None:
        return "mount_table_unreadable"
    targets = {os.path.normpath(locator)}
    try:
        targets.add(os.path.realpath(locator))
    except OSError:
        pass
    roots = {os.path.normpath(str(HOME)), os.path.normpath(str(HOME_AS_GIVEN))}
    roots.update(os.path.realpath(root) for root in tuple(roots))
    for point in mounts:
        for target in targets:
            if point == target or point.startswith(target.rstrip("/") + "/"):
                return "mount_inside_target"
            if target.startswith(point.rstrip("/") + "/") and any(
                    point.startswith(root.rstrip("/") + "/") for root in roots):
                return "mount_inside_target"
    return None


def expected_volume_refusal(name, expected):
    # Spec 090: recheck the volume identity under the reclaim guard.
    if not isinstance(expected, dict) or expected.get("require_owner_absent") is not True:
        return "skipped", "changed", False
    created = expected.get("created_at")
    labels = expected.get("labels")
    mountpoint = expected.get("mountpoint")
    if (not isinstance(created, str) or not created or not isinstance(labels, dict)
            or not isinstance(mountpoint, str)):
        return "skipped", "changed", False
    code, out, err = run(["docker", "volume", "inspect", name], 30)
    if code != 0:
        if "no such volume" in str(err).lower():
            return "already_absent", "already_absent", True
        return "failed", "volume_evidence_unreadable", False
    try:
        rows = json.loads(out or "[]")
    except ValueError:
        return "failed", "volume_evidence_unreadable", False
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        return "failed", "volume_evidence_unreadable", False
    row = rows[0]
    current = row.get("Labels")
    if current is None:
        current = {}
    if (row.get("Name") != name or row.get("CreatedAt") != created
            or not isinstance(current, dict) or dict(current) != labels
            or str(row.get("Mountpoint") or "") != mountpoint):
        return "skipped", "changed", False
    mtime = expected.get("data_mtime")
    if mtime is not None:
        code, out, _err = run(["sudo", "-n", "stat", "-c", "%Y",
                               "/var/lib/docker/volumes/" + name + "/_data"], 30)
        if code != 0:
            return "failed", "volume_evidence_unreadable", False
        try:
            current_mtime = int(out.strip())
        except ValueError:
            return "failed", "volume_evidence_unreadable", False
        if current_mtime != mtime:
            return "skipped", "changed", False
    return None


def volume_ownership_refusal(name):
    # Every standalone removal requires an orphan volume, including legacy plans.
    code, out, _err = run(["docker", "ps", "-aq", "--no-trunc", "--filter", "volume=" + name], 30)
    if code != 0:
        return "failed", "volume_evidence_unreadable", False
    if out.strip():
        return "skipped", "container_use", False
    match = WORKSPACE_VOLUME.fullmatch(name)
    if match is None:
        return "skipped", "changed", False
    workspace = match.group("workspace")
    try:
        entries = os.listdir(str(DEPLOY))
    except FileNotFoundError:
        entries = []
    except OSError:
        return "failed", "workspace_ownership_unreadable", False
    # The volume's workspace segment may be truncated: any checkout it could
    # name owns it (sandbox/resources/reclaim._workspace_matches).
    if any(entry == workspace or entry.startswith(workspace) or workspace.startswith(entry)
           for entry in entries):
        return "skipped", "owned_by_present_workspace", False
    # Admission writes source-family reservations under the same guard.
    try:
        reservations = json.loads((RUNTIME / "storage" / "reservations.json").read_text())
    except FileNotFoundError:
        reservations = []
    except (OSError, ValueError):
        return "failed", "workspace_ownership_unreadable", False
    if not isinstance(reservations, list):
        return "failed", "workspace_ownership_unreadable", False
    for reservation in reservations:
        if (not isinstance(reservation, dict) or type(reservation.get("expires_at")) not in (int, float)
                or not isinstance(reservation.get("target"), str) or not reservation["target"]):
            return "failed", "workspace_ownership_unreadable", False
        if reservation["expires_at"] > time.time():
            family = Path(reservation["target"]).name
            if workspace == family or workspace.startswith(family + "-workspace-"):
                return "skipped", "job_active_since_plan", False
    return None


def remove_path(path, expected):
    # Remove a tree by descriptor and verify it is actually gone.
    #
    # The walk starts at HOME and opens every component below it with
    # O_NOFOLLOW (``remove_tree_nofollow``): it never follows a link, never
    # crosses a device or enters a mount point (the mount table is read again
    # here), and removes the leaf only while its (st_dev, st_ino) is
    # ``expected``.  Containers run as root, so ``.pnpm-store`` subtrees are
    # root-owned: a permission failure is retried once through ``sudo -n``
    # running that same walk, never ``rm -rf``.  Reporting a partial removal
    # as success would corrupt the byte accounting and hide a real failure,
    # so absence is verified before any success is claimed.
    # The trusted root is the Sandbox home, resolved or as configured,
    # whichever the locator is written under.
    # Returns (absent, elevated, failure, verdict).  Without an expected
    # identity nothing is removed: whatever is there is not known to be the
    # planned tree.
    elevated = False
    failure = None
    if expected is None:
        return not os.path.lexists(str(path)), False, None, "changed"
    target = os.path.normpath(str(path))
    roots = [str(item).rstrip("/") for item in (HOME, HOME_AS_GIVEN)]
    roots = [item for item in roots if item and target.startswith(item + "/")]
    if not roots:
        return False, False, None, "path_escape"
    root = max(roots, key=len)
    components = target[len(root) + 1:].split("/")
    try:
        verdict = remove_tree_nofollow(root, components, expected, None)
    except PermissionError as exc:
        failure = exc
        elevated = True
        spec = json.dumps({"root": root, "components": components,
                           "expected": None if expected is None else list(expected)})
        code = run(["sudo", "-n", "python3", "-I", "-c", PRIVILEGED_REMOVER, spec], 120)[0]
        verdict = {0: None, 3: "mount", 4: "mount_table", 5: "changed", 6: "absent"}.get(code, "failed")
    except OSError as exc:
        failure = exc
        verdict = "failed"
    absent = not (path.exists() or path.is_symlink())
    return absent, elevated, failure, verdict


def apply_transaction_active():
    # Probe, never take, the host-apply transaction locks.  A missing or
    # unopenable file cannot be held by a transaction this user can observe.
    for path in RECLAIM_BLOCKING_LOCKS:
        try:
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        except OSError:
            continue
        try:
            fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EWOULDBLOCK, errno.EAGAIN):
                return True
        else:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            os.close(descriptor)
    return False


def take_reclaim_guard(wait_seconds=0.0):
    # Return a descriptor holding the shared host reclaim guard, or None when
    # another holder keeps it past wait_seconds or the file is not a safe
    # owner-only file.  The holder record (kind, pid, start time; never a path)
    # names this run to a refused publisher; release_reclaim_guard clears it.
    descriptor = -1
    try:
        guard_path = RUNTIME / "resources" / RECLAIM_GUARD_NAME
        guard_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        descriptor = os.open(
            str(guard_path), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600,
        )
        state = os.fstat(descriptor)
        if (not stat.S_ISREG(state.st_mode) or state.st_uid != os.getuid()
                or stat.S_IMODE(state.st_mode) & 0o077):
            raise OSError("unsafe reclaim guard")
        deadline = time.monotonic() + max(0.0, float(wait_seconds or 0))
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)
                continue
            break
        try:
            os.ftruncate(descriptor, 0)
            os.pwrite(descriptor, json.dumps({
                "holder": RECLAIM_GUARD_HOLDER, "pid": os.getpid(),
                "started_at": round(time.time(), 3),
            }, separators=(",", ":")).encode(), 0)
        except OSError:
            pass
        return descriptor
    except OSError:
        if descriptor >= 0:
            os.close(descriptor)
        return None


def release_reclaim_guard(descriptor):
    if descriptor is None:
        return
    try:
        os.ftruncate(descriptor, 0)
    except OSError:
        pass
    os.close(descriptor)


def reclaim_action():
    # Every reclaiming path on this host (manual and remote cleanup, the
    # pressure-triggered monitor, the scheduled routine) ends here, so one
    # non-blocking guard serializes each removal.  Busy is reported before any
    # manifest line exists.
    run_id = str(REQUEST.get("run_id") or "")
    if not re.fullmatch(r"[a-f0-9]{32}", run_id):
        return {"stage": "final", "ok": False, "reason": "invalid_run_id"}
    if apply_transaction_active():
        return {"stage": "final", "ok": False, "reason": "host_reclaim_busy",
                "detail": "apply_transaction"}
    guard = take_reclaim_guard()
    if guard is None:
        return {"stage": "final", "ok": False, "reason": "host_reclaim_busy",
                "detail": "guard"}
    held = {"fd": guard}
    try:
        return reclaim_run(held)
    finally:
        release_reclaim_guard(held["fd"])


def reclaim_checkout_action():
    # Stale-scope cleanup of one checkout.  A host older than this action
    # rejects its name before the probe runs, so a newer controller can never
    # reach that host's full stack teardown through "reclaim".  The checkout
    # identity the cleanup reviewed travels with it.
    expected = REQUEST.get("expected_identity")
    if not (isinstance(expected, list) and len(expected) == 2
            and all(type(value) is int and value >= 0 for value in expected)):
        return {"stage": "final", "ok": False, "reason": "invalid_candidates"}
    REQUEST["candidates"] = [{
        "seq": 0, "kind": "worktree", "locator": str(REQUEST.get("locator") or ""),
        "bytes": REQUEST.get("bytes"), "class": "stale", "tier": "stale",
        "reason": "stale_scope", "expected_identity": expected,
    }]
    REQUEST["workspace_ids"] = {}
    REQUEST["trigger"] = "stale_scope"
    return reclaim_action()


def checkout_refusal(candidate):
    # reclaim_checkout, under the guard and before anything else: the path is
    # still the checkout that was reviewed, and no lease was set on it since.
    locator = str(candidate.get("locator") or "")
    if candidate.get("kind") != "worktree":
        return "unsupported_resource_kind"
    try:
        info = os.lstat(locator)
    except FileNotFoundError:
        return None
    except OSError:
        return "path_unreadable"
    if [info.st_dev, info.st_ino] != candidate.get("expected_identity"):
        return "candidate_replaced"
    try:
        lease = json.loads((LEASE_DIR / (Path(locator).name + ".json")).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError, ValueError):
        return "workspace_lease"
    return "workspace_lease" if lease_active(lease, time.time()) else None


def reclaim_run(held=None):
    # held["fd"] is the guard descriptor while one is held.  It is held for
    # one candidate at a time (its rechecks, removal and record reconciliation)
    # and released before the next.
    if held is None:
        held = {"fd": None}
    run_id = str(REQUEST.get("run_id") or "")
    if not re.fullmatch(r"[a-f0-9]{32}", run_id):
        return {"stage": "final", "ok": False, "reason": "invalid_run_id"}
    trigger = str(REQUEST.get("trigger") or "manual")
    # reclaim_checkout never stops, removes or tears down anything but the
    # checkout itself.
    checkout_only = REQUEST.get("action") == "reclaim_checkout"
    candidates = REQUEST.get("candidates")
    if not isinstance(candidates, list):
        return {"stage": "final", "ok": False, "reason": "invalid_candidates"}
    try:
        DELETION_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
        manifest = DELETION_DIR / (run_id + ".jsonl")
        manifest_append(manifest, {
            "schema": 1, "run_id": run_id, "phase": "run_start",
            "trigger": trigger, "candidates": len(candidates),
            "at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        })
    except OSError:
        # Without a durable record we do not delete anything at all.
        return {"stage": "final", "ok": False, "reason": "manifest_unavailable"}
    before = shutil.disk_usage("/")
    outcomes = []
    budget_exhausted = False
    lost_evidence = {
        "mount_table_unreadable": "mount_table",
        "volume_evidence_unreadable": "container_engine",
        "container_evidence_unreadable": "container_engine",
        "workspace_ownership_unreadable": "workspace_ownership",
    }
    stop_reason = None
    reconciled = {
        "registry_removed": 0, "index_removed": 0, "index_pending": 0,
        "leases_removed": 0, "status": "complete",
    }
    workspace_ids = REQUEST.get("workspace_ids")
    workspace_ids = workspace_ids if isinstance(workspace_ids, dict) else {}
    settled = 0
    gap = False
    busy_streak = 0

    def settle():
        # Reconcile the records of what the last candidate removed while its
        # guard is still held (a publication cannot recreate the checkout in
        # between), then release the guard for the next candidate.
        nonlocal settled
        gone = {item["locator"] for item in outcomes[settled:]
                if item["status"] in {"removed", "already_absent"}}
        settled = len(outcomes)
        if gone and held["fd"] is not None:
            merge_reconciled(reconciled, reconcile_after_removal(gone, workspace_ids, False))
        elif gone:
            reconciled["status"] = "partial"
            reconciled.setdefault("reason", "host_reclaim_busy")
        release_reclaim_guard(held["fd"])
        held["fd"] = None

    # Legacy plans may list a workspace's volume before the workspace itself.
    # Let the teardown remove its own volumes, then check anything left for an owner.
    for candidate in sorted(candidates, key=lambda item: isinstance(item, dict) and item.get("kind") == "volume"):
        if held["fd"] is not None and len(outcomes) > settled:
            settle()
        if time.monotonic() >= DEADLINE:
            budget_exhausted = True
            break
        if not isinstance(candidate, dict):
            continue
        seq = candidate.get("seq")
        kind = str(candidate.get("kind") or "")
        locator = str(candidate.get("locator") or "")
        planned_bytes = candidate.get("bytes")
        if stop_reason is None and held["fd"] is None:
            if gap:
                # Let a waiting checkout publication take the guard first.
                time.sleep(RECLAIM_GUARD_GAP_SECONDS)
            held["fd"] = take_reclaim_guard(
                min(RECLAIM_GUARD_WAIT_SECONDS, max(DEADLINE - time.monotonic(), 0.0)))
            if held["fd"] is None:
                busy_streak += 1
                if busy_streak >= RECLAIM_GUARD_BUSY_LIMIT:
                    stop_reason = "host_reclaim_busy"
                refusal = "host_reclaim_busy"
                outcomes.append({
                    "seq": seq, "locator": locator, "status": "skipped",
                    "reason": refusal, "bytes": planned_bytes,
                    "elevated": False, "verified_absent": False,
                })
                manifest_append(manifest, {
                    "schema": 1, "run_id": run_id, "seq": seq, "phase": "outcome",
                    "path": locator, "status": "skipped", "reason": refusal,
                    "elevated": False, "verified_absent": False, "bytes": None,
                    "at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                })
                settled = len(outcomes)
                continue
            busy_streak = 0
        gap = kind == "worktree"
        now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        refusal = (stop_reason or (checkout_refusal(candidate) if checkout_only else None)
                   or refuse_target(kind, locator))
        if refusal is None and kind == "runtime" and (
                candidate.get("stop_containers") or candidate.get("remove_containers")):
            # Scratch directories never carry containers; a plan naming some
            # is not one this executor built.
            refusal = "unexpected_container_references"
        if refusal is not None:
            outcomes.append({
                "seq": seq, "locator": locator, "status": "skipped",
                "reason": refusal, "bytes": planned_bytes,
                "elevated": False, "verified_absent": False,
            })
            manifest_append(manifest, {
                "schema": 1, "run_id": run_id, "seq": seq, "phase": "outcome",
                "path": locator, "status": "skipped", "reason": refusal,
                "elevated": False, "verified_absent": False, "bytes": None,
                "at": now,
            })
            continue
        if kind == "volume":
            expected = None
        else:
            path = Path(locator)
            if kind != "worktree" and not (path.exists() or path.is_symlink()):
                outcomes.append({
                    "seq": seq, "locator": locator, "status": "already_absent",
                    "reason": "already_absent", "bytes": 0,
                    "elevated": False, "verified_absent": True,
                })
                manifest_append(manifest, {
                    "schema": 1, "run_id": run_id, "seq": seq,
                    "phase": "outcome", "path": locator,
                    "status": "already_absent", "reason": "already_absent",
                    "elevated": False, "verified_absent": True, "bytes": 0,
                    "at": now,
                })
                continue
            expected = candidate.get("expected_mtime")
            if expected is not None and path.exists():
                observed = entry_mtime(path)
                if observed is None or abs(float(observed) - float(expected)) > 1.0:
                    reason = "candidate_modified_since_plan"
                    outcomes.append({
                        "seq": seq, "locator": locator, "status": "skipped",
                        "reason": reason, "bytes": planned_bytes,
                        "elevated": False, "verified_absent": False,
                    })
                    manifest_append(manifest, {
                        "schema": 1, "run_id": run_id, "seq": seq,
                        "phase": "outcome", "path": locator,
                        "status": "skipped", "reason": reason,
                        "elevated": False, "verified_absent": False,
                        "bytes": None, "at": now,
                    })
                    continue
        identity = None
        # Absent before the teardown: only the stack may be removed.  A
        # checkout created at this path meanwhile is never the planned one.
        was_absent = False
        if kind != "volume":
            # Nothing mounted at or inside the target, checked before the
            # stack teardown; the removal walk checks again and deletes only
            # this (st_dev, st_ino).
            try:
                info = os.lstat(locator)
            except FileNotFoundError:
                refusal = None
                was_absent = True
            except OSError:
                refusal = "path_unreadable"
            else:
                identity = (info.st_dev, info.st_ino)
                refusal = mount_refusal(locator, read_mount_points())
            if refusal is not None:
                if refusal in lost_evidence:
                    stop_reason = "stopped_" + lost_evidence[refusal]
                outcomes.append({
                    "seq": seq, "locator": locator, "status": "skipped",
                    "reason": refusal, "bytes": planned_bytes,
                    "elevated": False, "verified_absent": False,
                })
                manifest_append(manifest, {
                    "schema": 1, "run_id": run_id, "seq": seq,
                    "phase": "outcome", "path": locator,
                    "status": "skipped", "reason": refusal,
                    "elevated": False, "verified_absent": False,
                    "bytes": None, "at": now,
                })
                continue
        manifest_append(manifest, {
            "schema": 1, "run_id": run_id, "seq": seq, "phase": "intent",
            "path": locator, "kind": kind, "bytes": planned_bytes,
            "class": candidate.get("class"), "tier": candidate.get("tier"),
            "reason": candidate.get("reason"), "trigger": trigger, "at": now,
        })
        teardown = None
        source_missing = kind != "volume" and (was_absent or not Path(locator).exists())
        if kind == "volume":
            # A keep-set request names the volume it checked; it is read
            # again here, under the guard, just before the removal.
            refused = (expected_volume_refusal(locator, candidate.get("expected_volume"))
                       if "expected_volume" in candidate else None)
            if refused is None:
                refused = volume_ownership_refusal(locator)
            if refused is not None:
                status, reason, absent = refused
            else:
                code, _out, err = run(["docker", "volume", "rm", locator], 60)
                if code == 0:
                    status, reason, absent = "removed", "removed", True
                elif code == 124:
                    status, reason, absent = "timed_out", "cleanup_timed_out", False
                elif "no such volume" in str(err).lower():
                    status, reason, absent = "already_absent", "already_absent", True
                else:
                    status, reason, absent = "failed", "cleanup_failed", False
            elevated = False
        else:
            if kind == "worktree":
                # Spec 066: a job may have been submitted to this workspace
                # since the plan; re-read the registry and keep it if so, or
                # if the registry cannot be read.
                try:
                    from sandbox.jobs import registry as job_registry
                    current = job_registry.read_resource_index(RUNTIME / "jobs" / "registry.sqlite3")
                    rows = current.get("jobs")
                    limit = getattr(job_registry, "RESOURCE_INDEX_LIMIT", 10000)
                    if (not isinstance(rows, list) or len(rows) >= limit or
                            any(not isinstance(job, dict) or
                                not isinstance(job.get("project_root"), str) or
                                not Path(job["project_root"]).is_absolute() or
                                not isinstance(job.get("lifecycle"), str)
                                for job in rows)):
                        raise ValueError("incomplete job evidence")
                    fresh = job_workspace_references(
                        rows, now=time.time(),
                        idle_seconds=FINISHED_JOB_IDLE_SECONDS)
                    canonical = str(Path(locator).resolve(strict=False))
                    busy = "retained_job" in fresh.get(canonical, ())
                    if candidate.get("reason") == "finished_job_idle":
                        busy = busy or "finished_job_idle" not in fresh.get(canonical, ())
                    # Admission writes its source-family reservation while
                    # holding the same reclaim-host guard as this candidate.
                    reservation_path = RUNTIME / "storage" / "reservations.json"
                    try:
                        reservations = json.loads(reservation_path.read_text())
                    except FileNotFoundError:
                        reservations = []
                    if not isinstance(reservations, list):
                        raise ValueError("invalid reservations")
                    for reservation in reservations:
                        if not isinstance(reservation, dict):
                            raise ValueError("invalid reservation")
                        expiry = reservation.get("expires_at")
                        if type(expiry) not in (int, float):
                            raise ValueError("unknown reservation expiry")
                        if expiry <= time.time():
                            continue
                        target = reservation.get("target")
                        if not isinstance(target, str) or not target:
                            raise ValueError("unknown reservation target")
                        target = str(Path(target).resolve(strict=False))
                        busy = busy or canonical == target or canonical.startswith(target + "-workspace-")
                except Exception:
                    busy = True
                if busy:
                    outcomes.append({
                        "seq": seq, "locator": locator, "status": "skipped",
                        "reason": "job_active_since_plan", "bytes": planned_bytes,
                        "elevated": False, "verified_absent": False,
                    })
                    manifest_append(manifest, {
                        "schema": 1, "run_id": run_id, "seq": seq,
                        "phase": "outcome", "path": locator, "status": "skipped",
                        "reason": "job_active_since_plan", "elevated": False,
                        "verified_absent": False, "bytes": None, "at": now,
                    })
                    continue
            if kind == "worktree":
                # Spec 066: remove the workspace's whole compose project
                # (containers that never bound the directory, its volumes and
                # networks) before the source; keep the source on failure.
                # Spec 080: a plan from a current controller names the
                # strays it reviewed (possibly none); an older plan has no
                # field and keeps the refusal of unlabeled containers.
                if checkout_only:
                    # Check only: an empty approved set refuses any container,
                    # volume or network the stack still has, before any change.
                    candidate = dict(candidate, stop_containers=[], remove_containers=[],
                                     teardown_scope={"containers": [], "volumes": [], "networks": []})
                teardown = teardown_workspace_stack(
                    run, Path(locator).name,
                    [c for c in candidate.get("stop_containers") or ()
                     if isinstance(c, str) and c],
                    record=lambda resource_kind, resource_id, **extra: manifest_append(manifest, dict({
                        "schema": 1, "run_id": run_id, "seq": seq, "phase": "intent",
                        "path": resource_id, "kind": resource_kind,
                        "workspace": locator, "at": now,
                    }, **extra)),
                    strays=candidate.get("remove_containers"),
                    checkout=locator,
                    # Spec 090: a keep-set request without a valid scope refuses.
                    scope=candidate.get("teardown_scope"),
                    require_scope=("teardown_scope" in candidate
                                   or candidate.get("require_teardown_scope") is True))
            verdict = None
            if teardown is not None and not teardown.get("ok"):
                absent, elevated, failure = False, False, None
            elif was_absent or identity is None:
                # Nothing to remove by identity: report what is there now.
                elevated, failure = False, None
                absent = not (os.path.lexists(locator))
                verdict = None if absent else "changed"
            else:
                absent, elevated, failure, verdict = remove_path(
                    Path(locator),
                    tuple(candidate["expected_identity"]) if checkout_only else identity)
            if teardown is not None and not teardown.get("ok"):
                unreadable = {
                    "bound_list_failed", "bound_inspect_failed", "inspect_failed", "inspect_invalid",
                    "list_projects_failed", "list_containers_failed", "list_volumes_failed",
                    "list_networks_failed", "volume_users_unknown", "stray_inspect_failed",
                }
                status = "failed"
                reason = ("container_evidence_unreadable" if any(
                    failure.split(":", 1)[0] in unreadable
                    for failure in teardown.get("failures") or ()
                ) else "stack_teardown_incomplete")
            elif verdict == "changed" and not absent:
                status, reason = "skipped", "candidate_replaced"
            elif verdict in {"mount", "mount_table", "path_escape"} and not absent:
                status, reason = "failed", {"mount": "mount_inside_target",
                                            "mount_table": "mount_table_unreadable",
                                            "path_escape": "path_escape"}[verdict]
            elif absent:
                status, reason = ("already_absent", "already_absent") if source_missing else ("removed", "removed")
            elif failure is not None and isinstance(failure, PermissionError):
                status, reason = "failed", "partial_removal_detected"
            else:
                status, reason = "failed", "partial_removal_detected"
        if reason in lost_evidence:
            stop_reason = "stopped_" + lost_evidence[reason]
        outcomes.append({
            "seq": seq, "locator": locator, "status": status, "reason": reason,
            "bytes": planned_bytes if status == "removed" else 0,
            "elevated": elevated, "verified_absent": bool(absent),
            "teardown": teardown,
        })
        manifest_append(manifest, {
            "schema": 1, "run_id": run_id, "seq": seq, "phase": "outcome",
            "path": locator, "status": status, "reason": reason,
            "elevated": elevated, "verified_absent": bool(absent),
            "bytes": planned_bytes if status == "removed" else 0,
            "teardown": teardown,
            "at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        })
    settle()
    if not checkout_only:
        # The sweep removes networks of other, unregistered instances.
        reconciled = _sweep_ranges(reconciled)
    after = shutil.disk_usage("/")
    return {
        "stage": "final",
        "ok": True,
        "run_id": run_id,
        "manifest_path": str(manifest),
        "outcomes": outcomes,
        "reconciled": reconciled,
        "budget_exhausted": budget_exhausted,
        "capacity_before": {
            "total_bytes": int(before.total), "used_bytes": int(before.used),
            "available_bytes": int(before.free),
            "reserved_bytes": max(
                int(before.total) - int(before.used) - int(before.free), 0,
            ),
        },
        "capacity_after": {
            "total_bytes": int(after.total), "used_bytes": int(after.used),
            "available_bytes": int(after.free),
            "reserved_bytes": max(
                int(after.total) - int(after.used) - int(after.free), 0,
            ),
        },
    }


def merge_reconciled(total, part):
    for key, value in part.items():
        if key in {"registry_removed", "index_removed", "index_pending", "leases_removed"}:
            total[key] = total.get(key, 0) + int(value or 0)
        elif key == "status" and value != "complete":
            total["status"] = value
        elif key == "reason":
            total.setdefault("reason", value)


def reconcile_after_removal(removed_paths, workspace_ids, sweep=True):
    # Drop records whose storage is gone, and name what could not be dropped.
    #
    # The index and the disk disagreed in both directions, so removal is the only
    # moment either side can be corrected without guessing.  Registry records go
    # through the typed repository; index records go through the sanctioned
    # workspace lifecycle command, which a host running an older runtime may not
    # have — in which case the count is reported as pending rather than implied
    # to be clean.
    result = {
        "registry_removed": 0, "index_removed": 0, "index_pending": 0,
        "leases_removed": 0, "status": "complete",
    }
    paths = {Path(item).name: str(item) for item in removed_paths if item}
    names = set(paths)
    if not names:
        return _sweep_ranges(result) if sweep else result
    try:
        from sandbox.project_registry import JsonRegistryRepository

        repository = JsonRegistryRepository(RUNTIME / "registry.json")
        for key, record in list(repository.read_only_all().items()):
            # Keys are `<root>::<label>`; match and remove by the record's own
            # root and label, so labelled instances are reconciled too.
            root = record.get("root") if isinstance(record, dict) else None
            if not isinstance(root, str) or not root:
                root = key.rsplit("::", 1)[0] if isinstance(key, str) else ""
            if not root:
                continue
            label = record.get("label") if isinstance(record, dict) else None
            # A legacy bare-root key carries no label; remove it by root.
            if not (isinstance(key, str) and "::" in key):
                label = None
            if Path(root).name in names and not Path(root).exists():
                if repository.remove(root, label if isinstance(label, str) and label else None):
                    result["registry_removed"] += 1
    except (AttributeError, ImportError, OSError, RuntimeError, ValueError):
        result["status"] = "partial"
        result["reason"] = "registry_unavailable"
    for name in sorted(names):
        workspace_id = (workspace_ids or {}).get(name)
        if not isinstance(workspace_id, str) or not workspace_id:
            continue
        code, _out, _err = run(
            # A caller's ID is not evidence: destroy checks, under the
            # workspace lock, that the record's own checkout is this removed path.
            [str(SB), "workspace", "destroy", "--workspace-id", workspace_id,
             "--removed-checkout", paths[name], "--confirm", "--json"], 20,
        )
        if code == 0:
            result["index_removed"] += 1
        else:
            result["index_pending"] += 1
    if result["index_pending"]:
        result["status"] = "partial"
        result.setdefault("reason", "index_reconciliation_unavailable")
    for name in sorted(names):
        if not LEASE_NAME.fullmatch(name):
            continue
        try:
            (LEASE_DIR / (name + ".json")).unlink()
            result["leases_removed"] += 1
        except OSError:
            pass
    return _sweep_ranges(result) if sweep else result


def _sweep_ranges(result):
    # Spec 063: reap removes stacks without `compose down`, so free the
    # development-range subnets of every instance no longer registered. It runs
    # on every reap, so an owner kept because its network survived is retried.
    if not (RUNTIME / "network-ranges" / "state.json").is_file():
        return result
    try:
        from sandbox.project_registry import JsonRegistryRepository
        from sandbox.remote_network.runtime import release_removed_instances

        registry = RUNTIME / "registry.json"

        def live():
            # A missing registry is no evidence that instances are gone.
            if not registry.is_file():
                raise FileNotFoundError("registry.json")
            return {record.get("instance") for record in
                    JsonRegistryRepository(registry).read_only_all().values()}

        swept = release_removed_instances(live, HOME)
    except Exception:
        result["status"] = "partial"
        result.setdefault("reason", "range_release_unavailable")
        return result
    result["range_allocations_released"] = swept["released"]
    if swept["retained"]:
        result["range_allocations_retained"] = len(swept["retained"])
        result["status"] = "partial"
        result.setdefault("reason", "range_networks_in_use")
    return result


def checkout_identity(path):
    try:
        status = os.lstat(path)
    except OSError:
        return None
    return [status.st_dev, status.st_ino]


def scan():
    global PHASE
    thorough = bool(REQUEST.get("thorough"))
    deep_requested = bool(REQUEST.get("deep"))
    resource_thorough = thorough and not deep_requested
    focus = REQUEST.get("focus")
    target_kind = REQUEST.get("target_kind")
    target_locator = str(REQUEST.get("target_locator") or "")
    targeted = bool(target_kind and target_locator)
    indexed_status = deep_requested and not targeted and focus is None
    usage = shutil.disk_usage("/")
    root_stat = os.stat("/")
    root_device = (
        str(os.major(root_stat.st_dev)) + ":" + str(os.minor(root_stat.st_dev))
    )
    capacity_scope_id = rid("capacity", root_device)
    identity_source = platform.node() + ":" + str(root_stat.st_dev) + ":" + str(HOME)
    identity = hashlib.sha256(identity_source.encode()).hexdigest()[:24]
    capacity = {
        "total_bytes": int(usage.total),
        "used_bytes": int(usage.used),
        "available_bytes": int(usage.free),
        "reserved_bytes": max(int(usage.total) - int(usage.used) - int(usage.free), 0),
    }
    # Capacity costs microseconds and is the one answer a full disk always
    # needs.  Publish it before any bounded work so a probe that is killed
    # later still reports it instead of reporting nothing at all.
    global ENVELOPE, PROGRESS
    ENVELOPE = {
        "stage": "envelope",
        "identity": identity,
        "capacity": capacity,
        "capacity_scope_id": capacity_scope_id,
        "resources": [],
        "category_outcomes": [{
            "category": "remote_probe", "status": "partial",
            "reason": "probe_incomplete_capacity_only",
        }],
        "drift": None,
        "deep_attribution": None,
    }
    emit(ENVELOPE)
    show_groups = not targeted and focus is None and REQUEST.get("storage_groups") is True
    if show_groups:
        # Next, so a probe killed in a later step still says what fills the disk.
        try:
            ENVELOPE["storage_groups"] = storage_groups(capacity["used_bytes"], live_cache=False)
        except Exception:
            ENVELOPE["storage_groups"] = None
    # Read before any evidence: a checkout that replaces this one later must
    # not inherit what was observed about it.
    reviewed_checkout = checkout_identity(target_locator) if target_kind == "worktree" else None
    enter_phase("workspace_ownership")
    workspace_projection = load_workspace_projection()
    enter_phase("lifecycle_evidence")
    (
        protected_paths,
        protected_projects,
        terminal_bindings,
        _jobs,
        artifacts,
        artifacts_complete,
        lifecycle_complete,
        lifecycle_outcomes,
    ) = lifecycle_evidence(workspace_projection)
    workspace_outcome = {
        "category": "workspace_ownership",
        "status": (
            "complete" if isinstance(workspace_projection, dict)
            and not (workspace_projection.get("counts") or {}).get("incomplete")
            and not (workspace_projection.get("counts") or {}).get("unresolved")
            and not (workspace_projection.get("counts") or {}).get("conflict")
            else "partial" if isinstance(workspace_projection, dict)
            else "unavailable"
        ),
        "reason": "workspace_index_unavailable" if workspace_projection is None else None,
    }
    PROGRESS = ([], list(lifecycle_outcomes) + [workspace_outcome])
    enter_phase("docker_inventory")
    if FAST:
        inventory = {
            "containers": [], "volumes": [], "networks": [], "images": [],
            "build_cache": [],
        }
        outcomes = [
            {"category": name, "status": "not_measured",
             "reason": "fast_mode_engine_inventory_skipped"}
            for name in (
                "docker_containers", "docker_volumes", "docker_networks",
                "docker_images", "docker_build_cache",
            )
        ]
    elif indexed_status:
        # Leave the directory observation and final projection their own
        # budget even when the engine is busy responding to metadata reads.
        inventory, outcomes = docker_inventory(budget=budget_share(0.35, reserve=8))
    else:
        inventory, outcomes = docker_inventory()
    outcomes.extend(lifecycle_outcomes)
    outcomes.append(workspace_outcome)
    resources = []
    PROGRESS = (resources, outcomes)
    deep = None
    if indexed_status:
        enter_phase("deep_attribution")
        try:
            deep = deep_attribution(
                capacity,
                tuple(Path(path) for path in protected_paths),
            )
            # Later checkpoints and a failure record keep the finished result.
            ENVELOPE["deep_attribution"] = deep
        except Exception:
            outcomes.append({
                "category": "deep_attribution", "status": "unavailable",
                "reason": "category_failure_isolated",
            })
        if show_groups:
            try:
                ENVELOPE["storage_groups"] = storage_groups(capacity["used_bytes"], live_cache=False)
            except Exception:
                pass  # Keep the early cached summary if the fresh projection failed.
    def host_breakdown():
        global PHASE
        for category, measure in (
            ("docker_storage", docker_storage_resources),
            ("host_filesystem", host_capacity_resources),
        ):
            enter_phase(category)
            try:
                category_resources, category_outcomes = measure(
                    thorough or deep_requested,
                )
            except Exception as exc:
                outcomes.append(failed_outcome(category, exc))
                continue
            resources.extend(category_resources)
            outcomes.extend(category_outcomes)

    # In deep mode these are answered from the directory index, so the engine
    # and host breakdown costs nothing extra and one command reports the whole
    # host. A thorough pass walks them with du instead, which on a large engine
    # store can take minutes; measure the managed, reclaim-relevant paths first
    # and give the monitoring-only breakdown what remains.
    host_breakdown_pending = not targeted and focus is None
    if host_breakdown_pending and (deep_requested or FAST):
        host_breakdown()
        host_breakdown_pending = False
    active_volumes = set()
    active_sources = set()
    active_projects = set()
    volume_users = {}
    image_users = {}
    enter_phase("docker_resource_classification")
    for container in inventory["containers"]:
        running = bool((container.get("State") or {}).get("Running"))
        labels = (container.get("Config") or {}).get("Labels") or {}
        project = owner(labels)
        if running and project:
            active_projects.add(project)
        if container.get("Image"):
            image_users.setdefault(container["Image"], []).append(container)
        for mount in container.get("Mounts") or ():
            if mount.get("Type") == "volume" and mount.get("Name"):
                volume_users.setdefault(mount["Name"], []).append(container)
                if running:
                    active_volumes.add(mount["Name"])
            if running and mount.get("Type") == "bind" and mount.get("Source"):
                active_sources.add(str(mount["Source"]))
    for container in inventory["containers"]:
        running = bool((container.get("State") or {}).get("Running"))
        labels = (container.get("Config") or {}).get("Labels") or {}
        project = owner(labels)
        owner_kind, owner_id, owner_evidence, owner_protected = (
            workspace_owner(workspace_projection, "compose_project", project)
            if project else ("unmanaged", None, ("ownership_unverified",), False)
        )
        oneoff = str(labels.get("com.docker.compose.oneoff") or "").lower() == "true"
        locator = str(container.get("Id") or container.get("Name") or "")
        if targeted and (target_kind != "container" or target_locator != locator):
            continue
        raw_size = container.get("SizeRw")
        measured = isinstance(raw_size, int) and not isinstance(raw_size, bool) and raw_size >= 0
        size_state = (
            "measured" if measured
            else "timed_out" if CONTAINER_SIZE_STATE == "timed_out"
            else "unavailable"
        )
        workspace_active = "workspace_active_reference" in owner_evidence
        if running or workspace_active:
            classification = "active"
            references = (("running_container",) if running else ()) + (
                ("workspace_active_reference",) if workspace_active else ()
            )
        elif owner_kind == "unknown":
            classification = "unverified"
            references = ()
        elif project in active_projects:
            classification = "retained"
            references = ("live_compose_project",)
        elif owner_protected or project in protected_projects:
            classification = "retained"
            references = ("instance_or_job_registry",)
        elif not project:
            classification = "unmanaged"
            references = ()
        elif oneoff and lifecycle_complete:
            classification = "disposable_cache"
            references = ()
        else:
            classification = "unverified"
            references = ()
        resources.append(observation(
            "container", locator, str(container.get("Name") or locator).lstrip("/"),
            owner_kind, owner_id, classification,
            size_state, raw_size if measured else None,
            raw_size if measured and classification == "disposable_cache" else 0,
            references,
            (
                *owner_evidence,
                "running" if running else (
                    "instance_or_job_registry" if project in protected_projects else
                    "compose_oneoff" if oneoff and lifecycle_complete else
                    "lifecycle_evidence_unavailable"
                ),
            ),
            engine=review_metadata("container", container, inventory["containers"], inventory.get("containers_complete", False)),
        ))
    for volume in inventory["volumes"]:
        name = volume.get("Name")
        if not isinstance(name, str) or not name:
            continue
        if targeted and (target_kind != "volume" or target_locator != name):
            continue
        project = owner(volume.get("Labels"))
        active = name in active_volumes
        owner_kind, owner_id, owner_evidence, owner_protected = (
            workspace_owner(workspace_projection, "compose_project", project)
            if project else ("unmanaged", None, ("ownership_unverified",), False)
        )
        state, measured_size, error = "not_measured", None, None
        if not project:
            classification = "unmanaged"
        elif active or "workspace_active_reference" in owner_evidence:
            classification = "active"
        elif owner_kind == "unknown":
            classification = "unverified"
        elif project in active_projects:
            classification = "retained"
        elif owner_protected or project in protected_projects:
            classification = "retained"
        else:
            classification = "unverified"
        size_evidence = ()
        if indexed_status:
            mountpoint = str(volume.get("Mountpoint") or "")
            measured_size = indexed_resource_size(mountpoint) if mountpoint else None
            if measured_size is not None:
                state, size_evidence = "measured", ("directory_index",)
        elif thorough and focus != "cache" and project and not active \
                and "workspace_active_reference" not in owner_evidence:
            mountpoint = str(volume.get("Mountpoint") or "")
            code, out, _err = run([
                "sudo", "-n", "du", "-sk", mountpoint,
            ], 12)
            if code == 0:
                try:
                    measured_size = int(out.split()[0]) * 1024
                    state = "measured"
                except (ValueError, IndexError):
                    state, error = "unavailable", "private volume measurement unavailable"
            elif code == 124:
                state, error = "timed_out", "volume measurement timed out"
            else:
                state, error = "unavailable", "private volume measurement unavailable"
        if (
            project
            and not active
            and project not in active_projects
            and owner_kind != "unknown"
            and not owner_protected
            and project not in protected_projects
            and lifecycle_complete
            and not indexed_status
            and state == "measured"
        ):
            classification = "stale_candidate"
        references = (
            ("live_container_mount",) if active else
            ("workspace_active_reference",)
            if "workspace_active_reference" in owner_evidence else
            ("live_compose_project",)
            if project in active_projects else
            ("instance_or_job_registry",)
            if owner_protected or project in protected_projects else ()
        )
        volume_evidence = (
            tuple(owner_evidence)
            if (
                active or project in active_projects
                or project in protected_projects
            ) else
            tuple((*owner_evidence, "registry_and_job_absence"))
            if lifecycle_complete else
            tuple((*owner_evidence, "lifecycle_evidence_unavailable"))
        ) if project else ("ownership_unverified",)
        engine_identity = str(volume.get("CreatedAt") or "")
        if engine_identity:
            volume_evidence = tuple((*volume_evidence, "engine_volume_identity"))
        resources.append(observation(
            "volume", name, name, owner_kind, owner_id,
            classification, state, measured_size,
            measured_size if classification == "stale_candidate" else 0,
            references,
            volume_evidence + size_evidence,
            (error,) if error else (),
            engine_identity=engine_identity,
            engine=review_metadata("volume", volume, volume_users.get(name, ()), inventory.get("containers_complete", False)),
        ))
    for network in inventory["networks"]:
        network_id = network.get("Id")
        network_name = str(network.get("Name") or network_id or "")
        if network_name in {"bridge", "host", "none"}:
            continue
        project = owner(network.get("Labels"))
        if not isinstance(network_id, str) or not network_id:
            continue
        if targeted and (
            target_kind != "network" or target_locator != network_id
        ):
            continue
        active = bool(network.get("Containers"))
        if project:
            owner_details = workspace_owner_details(
                workspace_projection, "compose_project", project,
            )
            owner_kind = owner_details["owner_kind"]
            owner_id = owner_details["owner_id"]
            owner_evidence = tuple(owner_details["evidence"])
            owner_protected = bool(owner_details["protected"])
            owner_lifecycle = owner_details["lifecycle"]
            active_references = tuple(owner_details["active_references"].items())
            owner_active = bool(owner_details["active"])
            classification = (
                "active" if active or owner_active else
                "retained" if project in active_projects else
                "retained" if owner_protected or project in protected_projects else
                # A stopped job is not sufficient evidence that its network
                # is stale; require an explicit lifecycle release signal.
                "unverified"
            )
            evidence = owner_evidence
            if not active and not owner_active \
                    and classification == "unverified":
                evidence += ("network_liveness_unverified",)
            references = ("connected_container",) if active else (
                ("workspace_active_reference",)
                if owner_active else (
                "live_compose_project",) if project in active_projects else (
                "instance_or_job_registry",) if owner_protected or project in protected_projects else ())
            refs_map = dict(active_references)
            if active and (refs_map.get("containers") is None or refs_map.get("containers", 0) < 1):
                refs_map["containers"] = 1
            active_references = tuple(sorted(refs_map.items()))
            references_unknown = any(
                count is None for _name, count in active_references
            )
            if references_unknown and not active and not owner_active:
                network_lifecycle = "indeterminate"
            elif owner_lifecycle in {"destroyed", "destroying"} and not active and not owner_active:
                network_lifecycle = "orphaned"
            elif active or owner_active:
                network_lifecycle = "active"
            elif owner_lifecycle in {"ready", "resetting", "provisioning"}:
                network_lifecycle = "idle"
            else:
                network_lifecycle = "indeterminate"
            allocation_state = "allocated" if owner_kind == "workspace" and owner_id else "unknown"
            last_observed = owner_details["observed_at"]
        else:
            labels = network.get("Labels")
            owner_kind = "foreign" if isinstance(labels, dict) and labels.get(
                "com.docker.compose.project"
            ) else "unmanaged"
            owner_id = None
            classification = "active" if active else "unmanaged"
            evidence = ("ownership_unverified",)
            references = ("connected_container",) if active else ()
            active_references = (("containers", 1),) if active else (("containers", 0),)
            network_lifecycle = "active" if active else "indeterminate"
            allocation_state = "unknown"
            last_observed = None
        resources.append(observation(
            "network", network_id, network_name,
            owner_kind, owner_id, classification,
            "measured", 0, 0, references, evidence,
            capacity_accounted=False,
            lifecycle=network_lifecycle,
            active_references=active_references,
            allocation_state=allocation_state,
            cleanup_eligible=False,
            last_observed=last_observed,
        ))
    used_images = {
        str(container.get("Image"))
        for container in inventory["containers"]
        if container.get("Image")
    }
    for image in inventory["images"]:
        locator = image.get("Id")
        if not isinstance(locator, str) or not locator:
            continue
        if targeted and (target_kind != "image" or target_locator != locator):
            continue
        project = owner((image.get("Config") or {}).get("Labels"))
        owner_kind, owner_id, owner_evidence, owner_protected = (
            workspace_owner(workspace_projection, "compose_project", project)
            if project else ("unmanaged", None, ("ownership_unverified",), False)
        )
        used = locator in used_images
        raw_size = image.get("Size")
        measured = (
            isinstance(raw_size, int)
            and not isinstance(raw_size, bool)
            and raw_size >= 0
        )
        classification = (
            "active" if used or "workspace_active_reference" in owner_evidence else
            "retained" if owner_protected or project in protected_projects else
            "unverified" if owner_kind == "unknown" else
            "unmanaged" if not project else
            "disposable_cache" if lifecycle_complete and inventory.get("containers_complete") else "unverified"
        )
        display = next(iter(image.get("RepoTags") or ()), locator)
        resources.append(observation(
            "image", locator, str(display), owner_kind, owner_id,
            classification,
            "measured" if measured else "unavailable",
            raw_size if measured else None,
            raw_size if measured and classification == "disposable_cache" else 0,
            (("container_image",) if used else ()) + (
                ("workspace_active_reference",)
                if "workspace_active_reference" in owner_evidence else ()
            ) if used or "workspace_active_reference" in owner_evidence else (
                ("instance_or_job_registry",)
                if owner_protected or project in protected_projects else ()
            ),
            owner_evidence,
            engine=review_metadata("image", image, image_users.get(locator, ()), inventory.get("containers_complete", False)),
        ))
    for record in inventory["build_cache"]:
        locator = record.get("ID")
        if (
            not isinstance(locator, str)
            or not locator.isalnum()
            or not 12 <= len(locator) <= 128
        ):
            continue
        if targeted and (
            target_kind != "build_cache" or target_locator != locator
        ):
            continue
        measured_size = byte_count(record.get("Size"))
        reclaimable = record.get("Reclaimable") is True
        mutable = record.get("Mutable") is True
        shared = record.get("Shared") is True
        parents = record.get("Parents") or ()
        try:
            usage_count = int(record.get("UsageCount") or 0)
        except (TypeError, ValueError):
            usage_count = -1
        managed_host = REQUEST.get("managed_host") is True
        eligible = (
            managed_host
            and reclaimable
            and not mutable
            and not shared
            and not parents
            and usage_count == 0
            and measured_size is not None
            and measured_size >= 0
        )
        resources.append(observation(
            "build_cache", locator, "build cache " + locator[:12],
            "sandbox" if managed_host else "unmanaged",
            REQUEST.get("remote_name") if managed_host else None,
            "disposable_cache" if eligible else "unverified",
            "measured" if measured_size is not None and measured_size >= 0
            else "unavailable",
            measured_size if measured_size is not None and measured_size >= 0
            else None,
            measured_size if eligible else 0,
            ("mutable_build_cache",) if mutable else (),
            (
                "buildx_disk_usage",
                "provisioned_sandbox_remote" if managed_host else
                "ownership_unverified",
                "engine_reports_reclaimable" if reclaimable else
                "engine_retained",
                "immutable" if not mutable else "mutable",
                "shared" if shared else "private",
                "root_record" if not parents else "parented_record",
                "unused" if usage_count == 0 else "used",
            ),
        ))
    enter_phase("managed_path_classification")
    skip_worktrees_for_cache = focus == "cache" and not targeted
    if resource_thorough and not FAST:
        managed_paths = []
        for root in ((RUNTIME,) if skip_worktrees_for_cache else (DEPLOY, RUNTIME)):
            try:
                managed_paths.extend(
                    path for path in sorted(root.iterdir(), key=lambda item: item.name)
                    if not (targeted and target_locator != str(path))
                    and indexed_size(path) is None
                    and cached_directory_size(path) is None
                )
            except OSError:
                continue
        index_paths(managed_paths, budget_share(0.6), count_links=True)
    leases = read_leases()
    for root, category in ((DEPLOY, "deploy_worktrees"), (RUNTIME, "sandbox_runtime")):
        enter_phase(category)
        if skip_worktrees_for_cache and root == DEPLOY:
            outcomes.append({
                "category": category, "status": "skipped",
                "reason": "cache_focus_skipped",
            })
            continue
        if targeted and target_kind not in {
            "worktree", "download_cache", "runtime", "job_artifact",
        }:
            continue
        if not root.is_dir():
            outcomes.append({"category": category, "status": "complete"})
            continue
        category_status = "complete"
        try:
            entries = sorted(root.iterdir(), key=lambda path: path.name)
        except OSError:
            outcomes.append({"category": category, "status": "unavailable"})
            continue
        for path in entries:
            if time.monotonic() >= DEADLINE:
                category_status = "timed_out"
                break
            if root == DEPLOY:
                if targeted and (
                    target_kind != "worktree" or target_locator != str(path)
                ):
                    continue
                is_workspace = "-workspace-" in path.name or ".workspace-" in path.name
                active = any(source == str(path) or source.startswith(str(path) + os.sep) for source in active_sources)
                protections = protected_paths.get(
                    str(path.resolve(strict=False)), (),
                )
                if active:
                    classification, references = "active", ("live_container_mount",)
                elif (
                    path.name in active_projects
                    or "sandbox-" + path.name in active_projects
                    or any(owns_compose_project(path.name, project) for project in active_projects)
                ):
                    classification, references = (
                        "retained", ("live_compose_project",),
                    )
                elif protections:
                    classification, references = "retained", protections
                elif lease_active(leases.get(path.name), time.time()):
                    classification, references = "retained", ("workspace_lease",)
                elif path.name == "hosts" or not is_workspace:
                    classification, references = (
                        "retained", ("permanent_or_base_deployment",),
                    )
                elif lifecycle_complete:
                    classification, references = "stale_candidate", ()
                else:
                    classification, references = "unverified", ()
                if is_workspace:
                    workspace_kind, workspace_id, workspace_evidence, _workspace_protected = workspace_owner(
                        workspace_projection, "runtime_instance", path.name,
                    )
                    if workspace_kind == "workspace":
                        owner_kind, owner_id = workspace_kind, workspace_id
                    elif workspace_kind == "unknown":
                        owner_kind, owner_id = "unknown", None
                        if classification == "stale_candidate":
                            classification = "unverified"
                        references = tuple(dict.fromkeys(
                            tuple(references) + tuple(workspace_evidence),
                        ))
                    else:
                        owner_kind, owner_id = "workspace", path.name
                else:
                    owner_kind, owner_id = "project", path.name
                state, measured_size, error = size(path, resource_thorough)
                if (
                    classification == "stale_candidate"
                    and state != "measured"
                ):
                    classification = "unverified"
                item = observation(
                    "worktree", str(path), path.name,
                    owner_kind, owner_id,
                    classification, state, measured_size,
                    measured_size if classification == "stale_candidate" else 0,
                    references,
                    (
                        "sandbox_deploy_root",
                        "registry_and_job_absence",
                    ) if (
                        is_workspace and not active and not protections
                        and lifecycle_complete
                    ) else (
                        "sandbox_deploy_root",
                        "lifecycle_evidence_unavailable",
                    ) if (
                        is_workspace and not active and not protections
                    ) else ("sandbox_deploy_root",),
                    (error,) if error else (),
                )
            else:
                is_cache = path.name == "dl-cache"
                resource_kind = "download_cache" if is_cache else "runtime"
                if targeted and (
                    target_kind != resource_kind
                    or target_locator != str(path)
                ):
                    continue
                state, measured_size, error = size(
                    path, (thorough or is_cache) and not (FAST or indexed_status),
                )
                classification = "unverified" if is_cache else "retained"
                if is_cache and state != "measured":
                    classification = "unverified"
                item = observation(
                    "download_cache" if is_cache else "runtime", str(path), path.name,
                    "sandbox", "sandbox", classification, state, measured_size,
                    measured_size if classification == "disposable_cache" and measured_size is not None else 0,
                    ("retention_policy",) if not is_cache else ("download_cache_idle_unverified",),
                    ("sandbox_runtime_root", "download_cache" if is_cache else "retention_unknown"),
                    (error,) if error else (),
                )
            item["age_seconds"] = age(path)
            if targeted and root == DEPLOY:
                # The checkout a stale cleanup reviews; reclaim_checkout
                # removes only this device and inode. None: it was replaced
                # while its evidence was collected.
                item["checkout_identity"] = (
                    reviewed_checkout if checkout_identity(path) == reviewed_checkout else None)
            resources.append(item)
            if state == "timed_out" and category_status == "complete":
                category_status = "timed_out"
        outcomes.append(budget_outcome(category, category_status))
    enter_phase("job_artifact_classification")
    terminal = {
        "succeeded", "failed", "timed_out", "cancelled", "interrupted",
    }
    artifact_status = "complete" if artifacts_complete else "unavailable"
    if resource_thorough and not FAST and not targeted:
        # A separate walk: du counts an inode once per invocation, so nesting
        # these under the runtime walk above would report them as empty.
        artifact_paths = []
        for artifact in artifacts:
            job_id = artifact.get("job_id")
            relative = artifact.get("stored_relative_path")
            if not (isinstance(job_id, str) and job_id
                    and isinstance(relative, str) and relative):
                continue
            path = (RUNTIME / "jobs" / job_id / relative).resolve(strict=False)
            if inside(path, RUNTIME / "jobs") and indexed_size(path) is None \
                    and (path_present(path) or path.is_symlink()):
                artifact_paths.append(path)
        index_paths(artifact_paths, budget_share(0.5), count_links=True)
    for artifact in artifacts:
        if time.monotonic() >= DEADLINE:
            artifact_status = "timed_out"
            break
        job_id = artifact.get("job_id")
        artifact_id = artifact.get("artifact_id")
        relative = artifact.get("stored_relative_path")
        if not all(
            isinstance(value, str) and value
            for value in (job_id, artifact_id, relative)
        ):
            continue
        path = (RUNTIME / "jobs" / job_id / relative).resolve(strict=False)
        try:
            path.relative_to((RUNTIME / "jobs").resolve(strict=False))
        except ValueError:
            continue
        if targeted and (
            target_kind != "job_artifact" or target_locator != str(path)
        ):
            continue
        if not path.exists() and not path.is_symlink():
            continue
        expired_by_time = False
        expires_at = artifact.get("expires_at")
        if isinstance(expires_at, str) and expires_at:
            try:
                expired_by_time = (
                    datetime.fromisoformat(
                        expires_at.replace("Z", "+00:00")
                    ).astimezone(timezone.utc)
                    <= datetime.now(timezone.utc)
                )
            except (TypeError, ValueError):
                pass
        expired = (
            artifact.get("job_lifecycle") in terminal
            and (
                artifact.get("status") == "expired"
                or expired_by_time
            )
        )
        state, measured_size, error = size(path, resource_thorough)
        classification = "disposable_cache" if expired else "retained"
        if classification == "disposable_cache" and state != "measured":
            classification = "unverified"
        resources.append(observation(
            "job_artifact", str(path),
            str(artifact.get("display_name") or artifact_id),
            "job", job_id, classification, state, measured_size,
            measured_size if classification == "disposable_cache" else 0,
            () if expired else ("job_retention",),
            ("job_registry", "terminal", "expired")
            if expired else ("job_registry", "retained"),
            (error,) if error else (),
        ))
    outcomes.append(budget_outcome("job_artifacts", artifact_status))
    if host_breakdown_pending:
        host_breakdown()
    reclaim = None
    if not targeted and focus != "cache" and REQUEST.get("reclaim") is not False:
        enter_phase("reclaim_inventory")
        engine_complete = not FAST and all(
            item.get("status") == "complete"
            for item in outcomes
            if isinstance(item, dict)
            and item.get("category") == "docker_containers"
        )
        try:
            reclaim = reclaim_inventory(
                inventory, protected_paths, terminal_bindings, workspace_projection,
                engine_complete, lifecycle_complete,
                index_only=indexed_status,
            )
        except Exception:
            reclaim = {
                "deployment_root": str(DEPLOY), "runtime_root": str(RUNTIME),
                "entries": [], "volumes": [], "scratch": [], "leases": {},
                "hosted_sites": [], "index_names": [], "status": "unavailable",
                "reason": "reclaim_inventory_failed", "truncated": False,
                "unmeasured_count": 0,
            }
        outcomes.append({
            "category": "reclaim_inventory",
            "status": reclaim.get("status", "unavailable"),
            "reason": reclaim.get("reason"),
        })
    if show_groups and not FAST:
        enter_phase("storage_groups")
        try:
            ENVELOPE["storage_groups"] = storage_groups(capacity["used_bytes"])
        except Exception:
            pass
    enter_phase("serialize")
    return {
        "identity": identity,
        "capacity": capacity,
        "capacity_scope_id": capacity_scope_id,
        "resources": resources,
        "category_outcomes": outcomes,
        "drift": None,
        "deep_attribution": deep,
        "storage_groups": ENVELOPE.get("storage_groups"),
        "reclaim": reclaim,
    }

def inside(path, root):
    try:
        path.resolve(strict=False).relative_to(root.resolve(strict=False))
        return True
    except (OSError, ValueError):
        return False

def remove():
    kind = REQUEST.get("kind")
    locator = str(REQUEST.get("locator") or "")
    expected_identity = REQUEST.get("expected_resource_id")
    if kind == "network":
        # A network locator alone cannot prove inactive leases, containers, or
        # jobs.  Keep network recovery in the confirmation-gated workspace
        # lifecycle and refuse direct deletion from resource cleanup.
        return {
            "status": "failed",
            "reason": "network_lifecycle_revalidation_required",
        }
    if kind == "worktree":
        # A checkout is removed only by the guarded reclaim executor, which
        # holds the host guard from its checks to the removal (action
        # "reclaim"); a bare remove carries no evidence.
        return {"status": "failed", "reason": "worktree_requires_reclaim"}
    if kind == "download_cache":
        # The one path kind a cleanup plan removes here, matched exactly as
        # scan() writes it.  remove_path opens every component from the
        # Sandbox home without following a link or entering a mount, and
        # removes only the directory lstat saw.
        if locator != str(RUNTIME / "dl-cache"):
            return {"status": "failed", "reason": "path_outside_managed_roots"}
        try:
            info = os.lstat(locator)
        except FileNotFoundError:
            return {"status": "already_absent", "reason": "already_absent"}
        except OSError:
            return {"status": "failed", "reason": "path_unreadable"}
        if not stat.S_ISDIR(info.st_mode):
            return {"status": "failed", "reason": "symlink" if stat.S_ISLNK(info.st_mode)
                    else "not_a_directory"}
        absent, _elevated, _failure, verdict = remove_path(Path(locator), (info.st_dev, info.st_ino))
        if not absent:
            return {"status": "failed", "reason": {
                "mount": "mount_inside_target", "mount_table": "mount_table_unreadable",
                "changed": "candidate_replaced", "path_escape": "path_escape",
            }.get(verdict, "partial_removal_detected")}
        try:
            os.mkdir(locator, 0o755)
        except OSError:
            pass
        return {"status": "removed", "reason": "removed"}
    if kind == "volume":
        if not isinstance(expected_identity, str) or not re.fullmatch(
            r"volume-[0-9a-f]{20}", expected_identity
        ):
            return {"status": "skipped", "reason": "volume_identity_required"}
        code, out, _err = run(["docker", "volume", "inspect", locator], 20)
        if code != 0:
            return {
                "status": "skipped", "reason": "revalidation_unavailable",
            }
        try:
            inspected = json.loads(out)
            if not isinstance(inspected, list) or len(inspected) != 1:
                raise ValueError
            current = inspected[0]
            if not isinstance(current, dict) or current.get("Name") != locator:
                raise ValueError
            created_at = current.get("CreatedAt")
            if not isinstance(created_at, str) or not created_at:
                return {"status": "skipped", "reason": "revalidation_unavailable"}
            current_identity = rid("volume", locator + "\0" + created_at)
        except (TypeError, ValueError, json.JSONDecodeError):
            return {"status": "skipped", "reason": "revalidation_unavailable"}
        if current_identity != expected_identity:
            return {"status": "skipped", "reason": "volume_identity_changed"}
    commands = {
        "volume": ["docker", "volume", "rm", locator],
        "container": ["docker", "container", "rm", locator],
        "network": ["docker", "network", "rm", locator],
        "image": ["docker", "image", "rm", locator],
    }
    if kind == "build_cache":
        if (
            not locator.isalnum()
            or not 12 <= len(locator) <= 128
        ):
            return {"status": "failed", "reason": "invalid_build_cache_id"}
        commands["build_cache"] = [
            "docker", "buildx", "prune", "--force", "--all",
            "--filter", "id=" + locator,
        ]
    argv = commands.get(kind)
    if argv is None:
        return {"status": "failed", "reason": "unsupported_resource_kind"}
    code, _out, _err = run(argv, 60)
    return {
        "status": "removed" if code == 0 else ("timed_out" if code == 124 else "failed"),
        "reason": "removed" if code == 0 else ("cleanup_timed_out" if code == 124 else "cleanup_failed"),
    }

ACTIONS = {
    "remove": remove,
    "reclaim": reclaim_action,
    "reclaim_checkout": reclaim_checkout_action,
    "lease": lease_action,
}

try:
    handler = ACTIONS.get(REQUEST.get("action"))
    output = handler() if handler is not None else scan()
    if handler is None:
        output["stage"] = "final"
    emit(output)
except Exception as exc:
    failure = dict(ENVELOPE or {})
    failure.update({
        "stage": "error",
        "error": "resource probe failed",
        "error_phase": PHASE,
        "error_type": type(exc).__name__,
    })
    measured_resources, measured_outcomes = PROGRESS or ((), ())
    failure["resources"] = list(measured_resources)
    failure["category_outcomes"] = [
        item for item in measured_outcomes
        if isinstance(item, dict) and item.get("category") != str(PHASE)
    ] + [{
        "category": str(PHASE), "status": "unavailable",
        "reason": "category_failure_isolated",
        "error_type": type(exc).__name__,
    }, {
        "category": "remote_probe", "status": "unavailable",
        "reason": "probe_failed_in_" + str(PHASE),
    }]
    emit(failure)
    sys.exit(1)
"""


def retained_terminal_bindings(jobs, protected_paths, reserved_paths, remote, complete, terminal):
    """Return reporting bindings only when every relevant job is proven."""
    from datetime import datetime
    from pathlib import Path
    import re

    if (not complete or not isinstance(jobs, list) or
            not isinstance(remote, str) or
            not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", remote)):
        return {}
    grouped = {}
    try:
        for job in jobs:
            if not isinstance(job, dict):
                return {}
            root = job.get("project_root")
            if not isinstance(root, str) or not root or not Path(root).is_absolute():
                return {}
            canonical = str(Path(root).resolve(strict=False))
            grouped.setdefault(canonical, []).append(job)
        bindings = {}
        for canonical, rows in grouped.items():
            if canonical in reserved_paths or "retained_job" not in protected_paths.get(canonical, ()):
                continue
            ids = []
            for job in rows:
                job_id, lifecycle, finished = job.get("job_id"), job.get("lifecycle"), job.get("finished_at")
                if (not isinstance(lifecycle, str) or lifecycle not in terminal or
                        job.get("target_kind") != "local" or job.get("remote_name") is not None or
                        job.get("cleanup_state") != "retained" or
                        not isinstance(finished, str) or not finished or
                        not isinstance(job_id, str) or
                        not re.fullmatch(r"(?:[0-9a-f]{16}|[0-9a-f]{32})", job_id)):
                    break
                try:
                    datetime.fromisoformat(finished.replace("Z", "+00:00"))
                except ValueError:
                    break
                ids.append(job_id)
            else:
                if ids and len(ids) <= 8 and len(set(ids)) == len(ids):
                    bindings[canonical] = {"remote": remote, "job_ids": sorted(ids)}
        return bindings
    except (OSError, TypeError, ValueError):
        return {}


def parse_job_list_payload(payload: dict) -> list[dict]:
    """Decode the canonical top-level job-list response.

    ``_program`` injects this exact function source into the isolated remote
    probe, keeping the host and remote consumers on one parser contract.
    """
    if not isinstance(payload, dict) or payload.get("ok") is not True:
        raise ValueError("job-list response must be a top-level ok object")
    if "data" in payload:
        raise ValueError("job-list response must expose top-level jobs")
    rows = payload.get("jobs")
    if not isinstance(rows, list):
        raise ValueError("job-list response jobs must be a top-level list")
    if not all(isinstance(item, dict) for item in rows):
        raise ValueError("job-list response jobs must contain objects")
    return rows


def _program(request: dict) -> str:
    import inspect

    encoded = json.dumps(request, sort_keys=True, separators=(",", ":"))
    parser_source = "\n\n".join((inspect.getsource(parse_job_list_payload),
                                 inspect.getsource(retained_terminal_bindings)))
    from . import workspace_teardown
    teardown_source = "\n\n".join((
        inspect.getsource(workspace_teardown.job_workspace_references),
        inspect.getsource(workspace_teardown.owns_compose_project),
        inspect.getsource(workspace_teardown.assess_stray_container),
        inspect.getsource(workspace_teardown.teardown_workspace_stack),
        inspect.getsource(workspace_teardown.read_mount_points),
        inspect.getsource(workspace_teardown.remove_tree_nofollow),
    ))
    return _REMOTE_PROGRAM.replace("__JOB_LIST_PARSER__", parser_source).replace(
        "__WORKSPACE_TEARDOWN__", teardown_source).replace(
        "__PRIVILEGED_REMOVER__", repr(workspace_teardown.privileged_remover_source())).replace(
        "__REQUEST__", repr(encoded),
    )


_STAGE_RANK = {"envelope": 0, "error": 1, "final": 2}


def _salvage_payload(stdout: str) -> dict | None:
    """Keep the richest complete probe record the transport delivered.

    The probe publishes a capacity envelope before it starts bounded work,
    re-publishes it with everything measured so far as each step starts, and
    writes the full record last.  A probe that is killed mid-write therefore
    still yields capacity plus every finished category, and names the step it
    was in, so a full disk never degrades to "unmeasurable".  Within a stage
    the newest record wins; reading newest first stops at the final record
    without parsing every checkpoint before it.
    """
    best = None
    best_rank = -1
    for line in reversed((stdout or "").splitlines()):
        line = line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            candidate = json.loads(line)
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        if not isinstance(candidate, dict) or not candidate.get("identity"):
            continue
        rank = _STAGE_RANK.get(str(candidate.get("stage") or ""), 0)
        if rank > best_rank:
            best, best_rank = candidate, rank
            if rank == _STAGE_RANK["final"]:
                break
    return best


def _observation(value: dict) -> ResourceObservation:
    owner = value.get("owner") or {}
    allocation = value.get("allocation") or {}
    return ResourceObservation(
        resource_id=value.get("resource_id"),
        kind=value.get("kind"),
        locator=value.get("locator"),
        display_name=value.get("display_name"),
        owner_kind=owner.get("kind"),
        owner_id=owner.get("id"),
        classification=value.get("classification"),
        size_state=value.get("size_state"),
        size_bytes=value.get("size_bytes"),
        reclaimable_bytes=value.get("reclaimable_bytes"),
        capacity_accounted=value.get("capacity_accounted", False),
        age_seconds=value.get("age_seconds"),
        references=tuple(value.get("references") or ()),
        evidence=tuple(value.get("evidence") or ()),
        errors=tuple(value.get("errors") or ()),
        lifecycle=value.get("lifecycle"),
        active_references=value.get("active_references") or (),
        allocation_state=allocation.get("state"),
        allocation_pool=allocation.get("pool"),
        cleanup_eligible=bool(value.get("cleanup_eligible", False)),
        last_observed=value.get("last_observed"),
        engine=value.get("engine"),
    )


class RemoteResourceAdapter:
    """Named-remote provider using the authenticated control-plane service."""

    def __init__(
        self,
        remote_name: str,
        *,
        remote_lookup: Callable | None = None,
        service_request: Callable | None = None,
        clock=utc_now,
    ) -> None:
        self.remote_name = remote_name
        self._remote_lookup = remote_lookup
        self._service_request = service_request
        self.clock = clock
        self._target: StorageTarget | None = None
        # resource_id -> [st_dev, st_ino] of the checkout revalidation saw.
        self._reviewed_checkouts: dict[str, list | str] = {}

    def _entry(self) -> dict:
        from .service import ResourceError

        if self._remote_lookup is None:
            from sandbox.core._remote import get_remote
            lookup = get_remote
        else:
            lookup = self._remote_lookup
        entry = lookup(self.remote_name)
        if not entry:
            raise ResourceError(
                f"unknown remote {self.remote_name!r}",
                "unknown_remote",
            )
        if not entry.get("provisioned"):
            raise ResourceError(
                f"remote {self.remote_name!r} is not provisioned",
                "remote_unreachable",
                retryable=True,
            )
        return entry

    def target(self) -> StorageTarget:
        entry = self._entry()
        if self._target is not None:
            return self._target
        seed = f"{self.remote_name}:{entry.get('ssh', '')}"
        return StorageTarget(
            "remote", self.remote_name,
            hashlib.sha256(seed.encode()).hexdigest()[:24],
        )

    def authoritative_target(self, *, budget_seconds: float = 10) -> StorageTarget:
        """Resolve the host identity used by persisted remote cleanup plans.

        ``target()`` must remain a cheap, side-effect-free fallback for
        transport setup.  A cleanup plan, however, is bound to the identity
        emitted by the host probe (which includes the host's device and
        Sandbox home).  Refresh that identity through the cache-only probe
        when a new client process has not observed the host yet.
        """
        if self._target is not None:
            return self._target
        from .service import ResourceError

        try:
            snapshot = self.observe(
                thorough=False,
                budget_seconds=max(float(budget_seconds), 1.0),
                progress=None,
                deep=False,
                directory_cache="cache_only",
            )
        except (
            ResourceError, OSError, RuntimeError, KeyError, TypeError, ValueError,
        ) as exc:
            raise ResourceError(
                "remote target identity could not be measured",
                "remote_target_unavailable",
                retryable=True,
            ) from exc
        if snapshot.capacity is None:
            raise ResourceError(
                "remote target identity could not be measured",
                "remote_target_unavailable",
                retryable=True,
            )
        return snapshot.target

    def _request(
        self, entry: dict, request: dict, timeout: float, *, cancellation=False,
    ) -> ProcessResult:
        """Submit a typed service request; never open SSH in production.

        ``service_request`` is an injected HTTP transport seam for tests and
        downstream adapters. It receives a protocol marker, never executable source.
        """
        if self._service_request is not None:
            execute = self._service_request
            try:
                kwargs = {
                    "input_data": json.dumps(request, separators=(",", ":")),
                    "timeout": max(int(timeout), 1),
                }
                try:
                    parameters = inspect.signature(execute).parameters.values()
                    accepts_cancellation = any(
                        item.name == "cancellation" or item.kind == item.VAR_KEYWORD
                        for item in parameters
                    )
                except (TypeError, ValueError):
                    accepts_cancellation = False
                if accepts_cancellation:
                    kwargs["cancellation"] = cancellation
                result = execute(entry, "POST /resources", **kwargs)
            except subprocess.TimeoutExpired as exc:
                return ProcessResult(("control-http",), 124, "", str(exc))
            return ProcessResult(
                tuple(getattr(result, "args", getattr(result, "argv", ("control-http",)))),
                int(result.returncode), str(result.stdout or ""), str(result.stderr or ""),
            )
        from sandbox.core._remote import remote_resource_request
        try:
            envelope = remote_resource_request(entry, request, timeout=max(int(timeout), 1))
        except RuntimeError as exc:
            return ProcessResult(("control-http",), 1, "", str(exc))
        result = envelope.get("result")
        if not isinstance(result, dict):
            return ProcessResult(("control-http",), 1, "", "invalid resource response")
        return ProcessResult(("control-http",), 0,
                             json.dumps(result, separators=(",", ":")), "")

    @staticmethod
    def _terminal(signal) -> str | None:
        from sandbox.resources.models import ResourceCancellationSignal

        if type(signal) is bool:
            return "cancelled" if signal else None
        if type(signal) is not ResourceCancellationSignal:
            return None
        return signal.terminal_status()

    @classmethod
    def _cancelled(cls, signal) -> bool:
        return cls._terminal(signal) == "cancelled"

    def observe(
        self, *, thorough: bool, budget_seconds: float,
        progress=None, focus: str | None = None, deep: bool = False,
        cancelled=False, directory_cache: str | None = None,
    ) -> ProviderSnapshot:
        entry = self._entry()
        initial_terminal = self._terminal(cancelled)
        if initial_terminal is not None:
            return ProviderSnapshot(
                self.target(), None, (),
                ({"category": "remote_probe", "status": initial_terminal},),
            )
        if progress:
            progress("remote_probe")
        response = self._request(entry, {
            "action": "observe",
            "thorough": bool(thorough),
            "budget_seconds": float(budget_seconds),
            "managed_host": bool(entry.get("provisioned")),
            "remote_name": self.remote_name,
            "focus": focus,
            "deep": bool(deep),
            "cancelled": self._cancelled(cancelled),
            "directory_cache": directory_cache or "auto",
            # Older servers ignore it and answer without the groups.
            "storage_groups": focus is None,
        }, budget_seconds + 5, cancellation=cancelled)
        payload = _salvage_payload(response.stdout)
        if payload is None:
            status = self._terminal(cancelled) or (
                "timed_out" if response.returncode == 124 else
                "disconnected" if response.returncode != 0 else "unavailable"
            )
            return ProviderSnapshot(
                self.target(), None, (),
                ({"category": "remote_probe", "status": status},),
            )
        identity = payload["identity"]
        resources = tuple(
            _observation(item) for item in payload.get("resources") or ()
        )
        target = StorageTarget("remote", self.remote_name, identity)
        self._target = target
        outcomes = list(payload.get("category_outcomes") or ())
        terminal = None
        if self._terminal(cancelled) is not None:
            terminal = self._terminal(cancelled)
        elif response.returncode == 124:
            terminal = "timed_out"
        elif response.returncode != 0:
            terminal = "disconnected"
        if terminal is not None:
            outcomes.append({"category": "remote_transport", "status": terminal})
        return ProviderSnapshot(
            target,
            payload.get("capacity"),
            resources,
            tuple(outcomes),
            payload.get("drift"),
            DeepAttribution.from_dict(payload.get("deep_attribution")),
            payload.get("capacity_scope_id"),
            payload.get("reclaim"),
            payload.get("storage_groups"),
        )

    # -- reclamation ------------------------------------------------------

    def reclaim(self, candidates, *, run_id: str, trigger: str = "manual",
                workspace_ids: dict | None = None,
                budget_seconds: float = 900) -> dict:
        """Execute one reviewed candidate set in a single bounded session.

        One request per candidate would mean hundreds of transport calls and
        hundreds of chances to lose the connection mid-run, so the reviewed set
        travels together and the host-side probe re-asserts every protection.
        """
        response = self._request(self._entry(), {
            "action": "reclaim",
            "run_id": run_id,
            "trigger": trigger,
            "candidates": list(candidates),
            "workspace_ids": dict(workspace_ids or {}),
            "budget_seconds": float(budget_seconds),
        }, budget_seconds + 10)
        return self._decode(response, "reclaim")

    def lease(self, op: str, *, name: str | None = None,
              expires_at: str | None = None,
              active_references: dict | None = None) -> dict:
        response = self._request(self._entry(), {
            "action": "lease",
            "op": op,
            "name": name,
            "expires_at": expires_at,
            "active_references": dict(active_references or {}),
            "budget_seconds": 20.0,
        }, 25)
        return self._decode(response, "lease")

    # -- scheduled cleanup routine (spec 057) -----------------------------

    def routine(self, action: str, **fields) -> dict:
        """Send one ``cleanup_routine_*`` action; return the host's result.

        The remote is resolved first, so an unknown or unprovisioned name is
        refused before any request leaves this machine.
        """
        from .service import ResourceError

        entry = self._entry()
        response = self._request(entry, {"action": action, **fields}, 60)
        if response.returncode != 0:
            raise ResourceError(
                "remote control endpoint is unreachable", "remote_unreachable",
                retryable=True,
            )
        try:
            payload = json.loads(response.stdout or "")
        except ValueError:
            payload = None
        # The control transport returns the result object; an injected
        # transport may hand back the whole envelope.
        if isinstance(payload, dict) and "result" in payload and "resource_schema" in payload:
            payload = payload["result"]
        if not isinstance(payload, dict) or not isinstance(payload.get("ok"), bool):
            raise ResourceError(
                "remote cleanup routine response is invalid", "response_invalid",
            )
        return payload

    def release_network(self, lifecycle: NetworkLifecycle | ResourceObservation | dict) -> dict:
        """Return a diagnostic release decision without opening SSH."""
        if isinstance(lifecycle, ResourceObservation):
            lifecycle = NetworkLifecycle.from_observation(lifecycle)
        elif isinstance(lifecycle, dict):
            lifecycle = NetworkLifecycle.from_dict(lifecycle)
        if not isinstance(lifecycle, NetworkLifecycle):
            raise TypeError("network lifecycle evidence is required")
        return lifecycle.release_decision(enabled=False)

    @staticmethod
    def _decode(response: ProcessResult, action: str) -> dict:
        if response.returncode == 124:
            return {"ok": False, "reason": f"{action}_timed_out"}
        for line in reversed((response.stdout or "").splitlines()):
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                payload = json.loads(line)
            except (TypeError, ValueError, json.JSONDecodeError):
                continue
            if isinstance(payload, dict):
                return payload
        return {"ok": False, "reason": f"{action}_response_invalid"}

    def revalidate(self, candidate: CleanupCandidate) -> ResourceObservation | None:
        from .service import CATEGORY_KINDS, RevalidationUnavailable
        def unavailable():
            return RevalidationUnavailable("cleanup revalidation evidence is unavailable",
                                 "measurement_unavailable", retryable=True)
        entry = self._entry()
        response = self._request(entry, {
            "action": "observe",
            "thorough": True,
            "budget_seconds": 30,
            "managed_host": bool(entry.get("provisioned")),
            "remote_name": self.remote_name,
            "target_kind": candidate.kind,
            "target_locator": candidate.locator,
        }, 32)
        if response.returncode != 0:
            raise unavailable()
        try:
            payload = _salvage_payload(response.stdout) or {}
            identity = payload["identity"]
            target = StorageTarget("remote", self.remote_name, identity)
            if self._target is not None and self._target != target:
                raise unavailable()
            self._target = target
            category = next((name for name, kinds in CATEGORY_KINDS.items()
                             if candidate.kind in kinds), None)
            outcomes = payload.get("category_outcomes") or ()
            if not category or not any(
                isinstance(row, dict) and row.get("category") == category
                and row.get("status") == "complete" for row in outcomes
            ):
                raise unavailable()
            rows = list(payload.get("resources") or ())
            resources = tuple(_observation(item) for item in rows)
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            raise unavailable()
        self._reviewed_checkouts.pop(candidate.resource_id, None)
        for row in rows:
            if (isinstance(row, dict) and row.get("resource_id") == candidate.resource_id
                    and row.get("kind") == "worktree"):
                # A host older than reclaim_checkout does not report the field.
                identity = row.get("checkout_identity", "unsupported")
                if identity == "unsupported" or (isinstance(identity, list) and len(identity) == 2
                        and all(type(value) is int and value >= 0 for value in identity)):
                    self._reviewed_checkouts[candidate.resource_id] = identity
        return next((
            item for item in resources
            if item.resource_id == candidate.resource_id
        ), None)

    def remove(self, candidate: CleanupCandidate) -> CleanupItemOutcome:
        if candidate.kind == "worktree":
            return self._reclaim_worktree(candidate)
        response = self._request(self._entry(), {
            "action": "remove",
            "kind": candidate.kind,
            "locator": candidate.locator,
            "expected_resource_id": candidate.resource_id,
            "budget_seconds": 60,
        }, 62)
        if response.returncode == 124:
            status, reason = "timed_out", "cleanup_timed_out"
        elif response.returncode != 0:
            status, reason = "indeterminate", "cleanup_outcome_unavailable"
        else:
            try:
                payload = json.loads(response.stdout)
                if not isinstance(payload, dict):
                    raise ValueError
                status = payload.get("status")
                reason = payload.get("reason")
                if status not in {
                    "removed", "already_absent", "failed", "timed_out", "skipped",
                }:
                    raise ValueError
                if not isinstance(reason, str) or not reason:
                    raise ValueError
                if status == "skipped" and reason not in {
                    "revalidation_unavailable", "volume_identity_changed", "volume_identity_required",
                }:
                    raise ValueError
            except (TypeError, ValueError, json.JSONDecodeError):
                status, reason = "indeterminate", "cleanup_outcome_unavailable"
        return CleanupItemOutcome(
            candidate.resource_id,
            status,
            reason,
            None if status == "indeterminate" else candidate.expected_size_bytes,
            False,
            self.clock(),
        )

    def _reclaim_worktree(self, candidate: CleanupCandidate) -> CleanupItemOutcome:
        """Remove a stale checkout through the host's guarded reclaim executor.

        Action ``reclaim_checkout`` holds the host reclaim guard, which
        checkout publication and job admission also take, and under it checks
        that the path is still the device and inode revalidation saw, that no
        lease was set, and the job, reservation, mount and Compose evidence,
        then removes only that checkout.  It never stops or removes a
        container, volume or network.  A host older than the action reports no
        checkout identity, so it is never asked and the checkout is kept.
        """
        import secrets

        identity = self._reviewed_checkouts.pop(candidate.resource_id, None)
        if identity is None:
            status, reason = "failed", "checkout_identity_unavailable"
        elif identity == "unsupported":
            status, reason = "failed", "checkout_reclaim_unsupported"
        else:
            response = self._request(self._entry(), {
                "action": "reclaim_checkout", "run_id": secrets.token_hex(16),
                "locator": candidate.locator, "expected_identity": list(identity),
                "bytes": candidate.expected_size_bytes, "budget_seconds": 120.0,
            }, 130)
            payload = self._decode(response, "reclaim_checkout")
            outcomes = payload.get("outcomes") if payload.get("ok") is True else None
            row = (outcomes[0] if isinstance(outcomes, list) and len(outcomes) == 1
                   and isinstance(outcomes[0], dict) else None)
            if (row is not None and row.get("locator") == candidate.locator
                    and row.get("status") in {"removed", "already_absent", "skipped", "failed", "timed_out"}
                    and isinstance(row.get("reason"), str) and row["reason"]):
                status, reason = row["status"], row["reason"][:64]
            elif outcomes == [] and payload.get("budget_exhausted"):
                status, reason = "skipped", "cleanup_budget_exhausted"
            elif payload.get("reason") == "host_reclaim_busy":
                status, reason = "skipped", "host_reclaim_busy"
            elif payload.get("reason") in {"manifest_unavailable", "invalid_candidates", "invalid_run_id"}:
                status, reason = "failed", str(payload["reason"])
            elif payload.get("reason") == "reclaim_checkout_timed_out":
                status, reason = "timed_out", "cleanup_timed_out"
            else:
                status, reason = "indeterminate", "cleanup_outcome_unavailable"
        return CleanupItemOutcome(
            candidate.resource_id, status, reason,
            None if status == "indeterminate" else candidate.expected_size_bytes,
            False, self.clock(),
        )


class LocalProbeAdapter:
    """Run the shipped probe program against the local host.

    The probe is the single implementation of host-side reclaim evidence and
    mutation.  Executing the same source locally keeps local and remote targets
    on one code path instead of letting a second classifier drift.
    """

    def __init__(self, *, python: str | None = None, home: str | None = None,
                 runner: Callable | None = None, clock=utc_now) -> None:
        import sys

        self.python = python or sys.executable or "python3"
        self.home = home
        self._runner = runner
        self.clock = clock

    def _run(self, request: dict, timeout: float) -> ProcessResult:
        if self._runner is not None:
            return self._runner(request, timeout)
        import os
        import sys
        from pathlib import Path as _Path

        environment = dict(os.environ)
        root = str(_Path(__file__).resolve().parents[2])
        environment["PYTHONPATH"] = (
            root + os.pathsep + environment["PYTHONPATH"]
            if environment.get("PYTHONPATH") else root
        )
        if self.home:
            environment["SANDBOX_HOME"] = str(self.home)
        try:
            completed = subprocess.run(
                [self.python, "-"], input=_program(request), text=True,
                capture_output=True, timeout=max(int(timeout), 1),
                env=environment, check=False,
            )
        except subprocess.TimeoutExpired as exc:
            out = (
                exc.stdout.decode("utf-8", "replace")
                if isinstance(exc.stdout, bytes)
                else (exc.stdout if isinstance(exc.stdout, str) else "")
            )
            err = (
                exc.stderr.decode("utf-8", "replace")
                if isinstance(exc.stderr, bytes)
                else (exc.stderr if isinstance(exc.stderr, str) else "")
            )
            return ProcessResult(
                (self.python, "-"), 124, out, err,
            )
        del sys
        return ProcessResult(
            (self.python, "-"), int(completed.returncode),
            completed.stdout or "", completed.stderr or "",
        )

    def observe_reclaim(self, *, budget_seconds: float = 30,
                        directory_cache: str = "auto", deep: bool = False) -> dict:
        response = self._run({
            "action": "observe",
            "thorough": False,
            "budget_seconds": float(budget_seconds),
            "managed_host": True,
            "remote_name": None,
            "focus": None,
            # Reclaim planning needs lifecycle, workspace, engine, and
            # deployment inventory. Capacity deep-attribution is unrelated
            # and can consume the shared deadline before deploy-src is read,
            # so only the host dashboard, which reports attribution, asks.
            "deep": bool(deep),
            "directory_cache": directory_cache,
        }, budget_seconds + 5)
        payload = _salvage_payload(response.stdout) or {}
        return payload

    def reclaim(self, candidates, *, run_id: str, trigger: str = "manual",
                workspace_ids: dict | None = None,
                budget_seconds: float = 900) -> dict:
        response = self._run({
            "action": "reclaim",
            "run_id": run_id,
            "trigger": trigger,
            "candidates": list(candidates),
            "workspace_ids": dict(workspace_ids or {}),
            "budget_seconds": float(budget_seconds),
        }, budget_seconds + 10)
        return RemoteResourceAdapter._decode(response, "reclaim")

    def lease(self, op: str, *, name: str | None = None,
              expires_at: str | None = None,
              active_references: dict | None = None) -> dict:
        response = self._run({
            "action": "lease",
            "op": op,
            "name": name,
            "expires_at": expires_at,
            "active_references": dict(active_references or {}),
            "budget_seconds": 20.0,
        }, 25)
        return RemoteResourceAdapter._decode(response, "lease")

    def release_network(self, lifecycle: NetworkLifecycle | ResourceObservation | dict) -> dict:
        if isinstance(lifecycle, ResourceObservation):
            lifecycle = NetworkLifecycle.from_observation(lifecycle)
        elif isinstance(lifecycle, dict):
            lifecycle = NetworkLifecycle.from_dict(lifecycle)
        if not isinstance(lifecycle, NetworkLifecycle):
            raise TypeError("network lifecycle evidence is required")
        return lifecycle.release_decision(enabled=False)
