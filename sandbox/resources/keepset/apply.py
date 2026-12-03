"""Host-local executor for the keep-set item kinds the probe does not remove.

Anonymous volumes, image tags, build cache above the cap, ``/tmp`` items
and orphan ``deploy-src/hosts/<project>`` sources (spec 090). Checkouts and workspace package volumes stay on the shipped
probe executor. Every item is revalidated against fresh evidence right before
its removal, appended to the run's deletion manifest as an intent and then an
outcome, and removed without force: ``docker volume rm`` and ``docker image
rm`` refuse an object in use. Losing safety evidence stops the pass with a
partial outcome; it is never recorded as a removal failure.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import shutil
import time
from typing import Any

from ..reclaim_service import EvidenceLost
from . import evidence as ev
from .policy import (HostCleanupPolicy, KeepSetItem, evidence_digest, hosted_image_keep,
                     hosted_source_keep)

SEQ_BASE = 100000
APPLY_KINDS = ("volume", "image", "build_cache", "tmp", "hosted_source")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def manifest_append(path: Path, record: Mapping[str, Any]) -> None:
    """The probe's durable append (O_APPEND + fsync, no temporary file), so
    the record survives a host with zero free bytes and shares its format."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor = os.open(str(path), os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600)
    try:
        os.write(descriptor, (json.dumps(dict(record), sort_keys=True,
                                         separators=(",", ":")) + "\n").encode())
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


class Revalidator:
    """Fresh, per-item checks. Returns ``None`` to remove or a skip reason.

    Every safety source is read again for every item: ``pins``,
    ``busy_paths`` and ``image_refs`` raise :class:`EvidenceLost` (or return
    an incomplete answer) instead of reusing an older snapshot, and
    ``safety`` names engine, hosted-site or lease evidence that became
    unreadable.
    """

    def __init__(self, *, policy: HostCleanupPolicy, run: ev.Runner, now: Callable[[], float],
                 pins: Callable[[], Mapping[str, Any]],
                 busy_paths: Callable[[], frozenset],
                 safety: Callable[[], str | None],
                 uid: int | None = None, tmp_root: str = "/tmp",
                 sandbox_home: Path | None = None,
                 image_refs: Callable[[], tuple[frozenset, bool]] | None = None) -> None:
        self.policy = policy
        self.run = run
        self.now = now
        self.pins = pins
        self.busy_paths = busy_paths
        self.safety = safety
        self.uid = os.getuid() if uid is None else uid
        self.tmp_root = os.path.normpath(tmp_root)
        self.sandbox_home = Path(sandbox_home) if sandbox_home is not None else None
        self.image_refs = image_refs or (
            (lambda: ev.hosted_image_refs(self.sandbox_home)) if self.sandbox_home is not None
            else (lambda: (frozenset(), True)))

    def __call__(self, item: KeepSetItem) -> str | None:
        lost = self.safety()
        if lost:
            raise EvidenceLost(lost)
        pins = self.pins()
        if item.locator in pins or item.identity in pins:
            return "pinned"
        try:
            if item.kind == "volume":
                return self._volume(item)
            if item.kind == "image":
                return self._image(item)
            if item.kind == "build_cache":
                return self._cache(item)
            if item.kind == "tmp":
                return self._tmp(item)
            if item.kind == "hosted_source":
                return self._hosted_source(item)
        except (OSError, ValueError) as exc:
            if str(exc) == "container_engine_unavailable":
                raise EvidenceLost("container_engine") from None
            return "revalidation_failed"
        return "unsupported_resource_kind"

    def _volume(self, item: KeepSetItem) -> str | None:
        state = ev.volume_state(self.run, item.locator)
        if state is None:
            return "already_absent"
        if state["users"]:
            return "container_use"
        digest = evidence_digest(state.get("created_at"), sorted((state.get("labels") or {}).items()))
        if digest != item.digest:
            return "changed"
        if self.policy.cotenant_for_volume(item.locator, state.get("labels")):
            return "cotenant"
        if item.basis == "dedicated_host" and not self.policy.dedicated_ownership:
            return "unknown_ownership"
        stamps = [value for value in (state.get("created_at"), state.get("data_mtime"))
                  if isinstance(value, (int, float))]
        latest = max(stamps) if stamps else None
        if latest is None or latest > self.now() or self.now() - latest < self.policy.idle_window_seconds:
            return "recent"
        return None

    def _image(self, item: KeepSetItem) -> str | None:
        state = ev.image_state(self.run, item.locator)
        if state is None:
            return "already_absent"
        if evidence_digest(state.get("id"), state.get("created")) != item.digest:
            return "changed"
        if state["users"]:
            return "container_use"
        if item.basis == "dedicated_host" and not self.policy.dedicated_ownership:
            return "unknown_ownership"
        if not item.extra.get("image_id") or item.extra.get("image_id") != state.get("id"):
            return "changed"
        # A hosted site registered since the plan may name this tag before it
        # has a container; read the Compose files again right before removal.
        refs, complete = self.image_refs()
        if not complete:
            raise EvidenceLost("hosted_site_configuration")
        tagged = item.locator != item.extra.get("image_id")
        keep = hosted_image_keep(item.locator, tagged, refs, True)
        if keep:
            return keep
        return None

    def _cache(self, item: KeepSetItem) -> str | None:
        if item.basis == "dedicated_host" and not self.policy.dedicated_ownership:
            return "unknown_ownership"
        if any(c.build_cache for c in self.policy.cotenants):
            return "cotenant"
        total = ev.build_cache_total(self.run)
        if total is None:
            return "cache_unreadable"
        if total <= self.policy.build_cache_cap_bytes:
            return "within_cap"
        return None

    def _tmp(self, item: KeepSetItem) -> str | None:
        path = Path(item.locator)
        if os.path.normpath(str(path.parent)) != self.tmp_root:
            return "not_direct_tmp_child"
        state = ev.tmp_item_state(path, deadline=time.monotonic() + 30)
        if state is None:
            return "already_absent"
        if state["symlink"]:
            return "symlink"
        if not (state["is_dir"] or state["regular"]):
            return "special_file"
        if state["uid"] != self.uid:
            return "not_owned"
        if self.policy.cotenant_for_tmp(path.name, str(path)):
            return "cotenant"
        if item.basis == "dedicated_host" and not self.policy.dedicated_ownership:
            return "unknown_ownership"
        if str(path) in self.busy_paths():
            return "in_use"
        if not state["walk_complete"]:
            return "activity_unknown"
        newest = state.get("newest_mtime")
        if newest is None or newest > self.now() or self.now() - newest < self.policy.idle_window_seconds:
            return "recent"
        if evidence_digest(state["inode"], newest, state["uid"]) != item.digest:
            return "changed"
        return None

    def _hosted_source(self, item: KeepSetItem) -> str | None:
        if self.sandbox_home is None:
            return "unsupported_resource_kind"
        path = Path(item.locator)
        root = self.sandbox_home / "deploy-src" / "hosts"
        if os.path.normpath(str(path.parent)) != os.path.normpath(str(root)):
            return "not_direct_hosts_child"
        unsafe = ev.hosted_source_path_safe(self.sandbox_home, path)
        if unsafe:
            return unsafe
        mounted = ev.mounted_within(self.run, path)
        if mounted is None:
            raise EvidenceLost("mount_table")
        if mounted:
            return "mount"
        state = ev.hosted_source_state(path, deadline=time.monotonic() + 60)
        if state is None:
            return "already_absent"
        references = ev.hosted_references(self.sandbox_home)
        if not references.get("complete"):
            raise EvidenceLost("hosted_site_registry")
        containers = ev.container_rows(self.run)
        if containers is None:
            raise EvidenceLost("container_engine")
        keep = hosted_source_keep({**state, "name": path.name, "path": str(path)}, references,
                                  containers, self.policy, now=self.now(), pins=self.pins(),
                                  in_use=self.busy_paths())
        if keep:
            return keep
        if evidence_digest(state["inode"], state["newest_mtime"], state["uid"]) != item.digest:
            return "changed"
        return None


class _StopAfterItem(EvidenceLost):
    """Evidence lost while removing one item: record ``status``/``reason`` and stop."""

    def __init__(self, evidence: str, status: str, reason: str) -> None:
        super().__init__(evidence)
        self.status = status
        self.reason = reason


def remove_tree_nofollow(path, mounts):
    """Remove ``path`` without following a link, leaving its device or entering a mount.

    Stdlib only, imports inside: the privileged retry runs this same source
    with ``python3 -I`` (see :func:`_privileged_remover`). Every directory is
    reached by ``openat`` with ``O_NOFOLLOW`` from ``/`` along the canonical
    ``path``, so a directory swapped for a symlink fails the open instead of
    being followed. ``mounts`` lists the host's mount points (``None`` reads
    ``/proc/self/mountinfo``). Before entering a directory its path must not
    be a mount point, its device must be the root's, and its ``(st_dev,
    st_ino)`` must not be any mount point's (a same-filesystem bind mount
    of it elsewhere). Returns None once removed, ``"mount"`` on a mount
    crossing (nothing more is removed), ``"mount_table"`` when ``mounts`` is
    None and the table cannot be read; raises OSError otherwise.
    """
    import os
    import stat

    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    target = os.path.normpath(str(path))
    parts = [part for part in target.split("/") if part]
    if not target.startswith("/") or not parts:
        raise OSError("refusing an unsafe path")
    if mounts is None:
        mounts = []
        try:
            with open("/proc/self/mountinfo", "r", encoding="utf-8", errors="surrogateescape") as table:
                for line in table:
                    fields = line.split(" ")
                    if len(fields) < 5:
                        return "mount_table"
                    point, index = fields[4], 0
                    decoded = ""
                    while index < len(point):
                        chunk = point[index:index + 4]
                        if len(chunk) == 4 and chunk[0] == "\\" and chunk[1:].isdigit():
                            decoded += chr(int(chunk[1:], 8))
                            index += 4
                        else:
                            decoded += point[index]
                            index += 1
                    mounts.append(decoded)
        except OSError:
            return "mount_table"
        if not mounts:
            return "mount_table"
    points = {os.path.normpath(str(mount)) for mount in mounts}
    prefix = target.rstrip("/") + "/"
    if any(point == target or point.startswith(prefix) for point in points):
        return "mount"
    identities = set()
    for point in points:
        if point in ("/proc", "/sys") or point.startswith(("/proc/", "/sys/")):
            continue
        try:
            info = os.stat(point)
        except OSError:
            continue
        identities.add((info.st_dev, info.st_ino))

    def empty(directory, where, device):
        with os.scandir(directory) as entries:
            names = [entry.name for entry in entries]
        for name in names:
            info = os.stat(name, dir_fd=directory, follow_symlinks=False)
            if not stat.S_ISDIR(info.st_mode):
                os.unlink(name, dir_fd=directory)
                continue
            child_path = where + "/" + name
            if (child_path in points or info.st_dev != device
                    or (info.st_dev, info.st_ino) in identities):
                return "mount"
            child = os.open(name, flags, dir_fd=directory)
            try:
                opened = os.fstat(child)
                if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                    raise OSError("directory replaced during removal: " + child_path)
                crossing = empty(child, child_path, device)
            finally:
                os.close(child)
            if crossing:
                return crossing
            os.rmdir(name, dir_fd=directory)
        return None

    parent = os.open("/", flags)
    try:
        for part in parts[:-1]:
            following = os.open(part, flags, dir_fd=parent)
            os.close(parent)
            parent = following
        leaf = os.open(parts[-1], flags, dir_fd=parent)
        try:
            info = os.fstat(leaf)
            if (info.st_dev, info.st_ino) in identities:
                return "mount"
            crossing = empty(leaf, target, info.st_dev)
        finally:
            os.close(leaf)
        if crossing:
            return crossing
        os.rmdir(parts[-1], dir_fd=parent)
    finally:
        os.close(parent)
    return None


def _privileged_remover() -> str:
    import inspect

    return inspect.getsource(remove_tree_nofollow) + (
        "\nimport sys\n"
        "try:\n"
        "    verdict = remove_tree_nofollow(sys.argv[1], None)\n"
        "except OSError:\n"
        "    sys.exit(1)\n"
        "sys.exit({None: 0, 'mount': 3, 'mount_table': 4}.get(verdict, 1))\n"
    )


def _remove_hosted_source(item: KeepSetItem, *, run: ev.Runner, sandbox_home: Path | None,
                          recheck: Callable[[KeepSetItem], str | None] | None = None) -> tuple[str, str]:
    """Remove one orphan hosted source under its source lock (``host apply`` takes it too).

    Under the lock the path is checked again (no symlinked ``deploy-src``,
    ``hosts`` or leaf, canonical path directly under ``deploy-src/hosts``,
    nothing mounted at or below it) and ``recheck`` repeats every reference
    check (records, leases, containers, processes, pins) before anything is
    removed. :class:`EvidenceLost` from ``recheck`` propagates, and so does
    an unreadable mount table (``mount_table``): it stops the run instead of
    skipping only this item. Removal walks the canonical path by descriptor
    without following links (:func:`remove_tree_nofollow`); a permission
    failure is retried once through ``sudo -n`` with that same walk, never
    a recursive ``rm``.
    """
    if sandbox_home is None:
        return "skipped", "unsupported_resource_kind"
    path = Path(item.locator)
    project = path.name
    guard = Path(sandbox_home) / ".sandbox"
    lock = guard / f"host-source-{project}.lock"
    try:
        guard.mkdir(mode=0o700, exist_ok=True)
        if guard.is_symlink() or lock.is_symlink():
            return "skipped", "unsafe_path"
        descriptor = os.open(str(lock), os.O_CREAT | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except OSError:
        return "skipped", "source_lock_unavailable"
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return "skipped", "source_lock_busy"
        # An apply takes its lease before the source lock: check again under it.
        try:
            names = os.listdir(guard)
        except OSError:
            return "skipped", "apply_leases_unreadable"
        if any(name.startswith(f"host-apply-{project}-") for name in names):
            return "skipped", "active_apply"
        if not path.exists() and not path.is_symlink():
            return "already_absent", "already_absent"
        unsafe = ev.hosted_source_path_safe(Path(sandbox_home), path)
        if unsafe:
            return ("already_absent", "already_absent") if unsafe == "already_absent" \
                else ("skipped", unsafe)
        mounts = ev.mount_targets(run)
        if mounts is None:
            raise EvidenceLost("mount_table")
        if ev.mounted_within(run, path, mounts=mounts):
            return "skipped", "mount"
        if recheck is not None:
            reason = recheck(item)
            if reason:
                return ("already_absent", "already_absent") if reason == "already_absent" \
                    else ("skipped", reason)
        canonical = os.path.realpath(path)
        try:
            verdict = remove_tree_nofollow(canonical, mounts)
        except PermissionError:
            # Container-written files are root-owned: one non-interactive
            # retry with the same no-follow, one-device walk.
            code, _out, _err = run(["sudo", "-n", "python3", "-I", "-c", _privileged_remover(),
                                    canonical], 300)
            verdict = {0: None, 3: "mount", 4: "mount_table"}.get(code, "failed")
        except OSError:
            verdict = "failed"
        if verdict == "mount":
            return "failed", "mount_inside_source"
        gone = not (path.exists() or path.is_symlink())
        if verdict == "mount_table":
            raise _StopAfterItem("mount_table", "removed" if gone else "failed",
                                 "removed" if gone else "partial_removal_detected")
        return ("removed", "removed") if gone else ("failed", "partial_removal_detected")
    finally:
        os.close(descriptor)


def _remove(item: KeepSetItem, *, run: ev.Runner, policy: HostCleanupPolicy,
            sandbox_home: Path | None = None,
            recheck: Callable[[KeepSetItem], str | None] | None = None) -> tuple[str, str]:
    if item.kind == "volume":
        code, _out, err = run(["docker", "volume", "rm", item.locator], 60)
    elif item.kind == "image":
        code, _out, err = run(["docker", "image", "rm", item.locator], 120)
    elif item.kind == "build_cache":
        cap = f"{int(policy.build_cache_cap_bytes)}b"
        code, _out, err = run(["docker", "buildx", "prune", "-f", "--max-used-space", cap], 900)
        if code != 0 and code != 124 and "unknown flag" in str(err).lower():
            code, _out, err = run(["docker", "builder", "prune", "-f", "--keep-storage", cap], 900)
    elif item.kind == "hosted_source":
        return _remove_hosted_source(item, run=run, sandbox_home=sandbox_home, recheck=recheck)
    elif item.kind == "tmp":
        path = Path(item.locator)
        try:
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            else:
                path.unlink()
        except FileNotFoundError:
            return "already_absent", "already_absent"
        except OSError:
            return "failed", "partial_removal_detected"
        return ("failed", "partial_removal_detected") if (path.exists() or path.is_symlink()) \
            else ("removed", "removed")
    else:
        return "skipped", "unsupported_resource_kind"
    if code == 0:
        return "removed", "removed"
    if code == 124:
        return "timed_out", "cleanup_timed_out"
    text = str(err).lower()
    if "no such" in text:
        return "already_absent", "already_absent"
    if "in use" in text or "conflict" in text or "being used" in text:
        return "skipped", "container_use"
    return "failed", "cleanup_failed"


def apply_items(items: Iterable[KeepSetItem], *, run_id: str, manifest: Path,
                revalidate: Callable[[KeepSetItem], str | None], run: ev.Runner,
                policy: HostCleanupPolicy, deadline: float,
                trigger: str = "scheduled_routine", sandbox_home: Path | None = None) -> dict:
    """Revalidate and remove each item; never raises for one item's failure."""
    outcomes: list[dict] = []
    stopped = None
    budget_exhausted = False
    for index, item in enumerate(items):
        if item.kind not in APPLY_KINDS or item.decision != "remove":
            continue
        seq = SEQ_BASE + index
        record = {"schema": 1, "run_id": run_id, "seq": seq, "path": item.locator,
                  "kind": item.kind, "identity": item.identity, "at": _now_iso()}
        if stopped is not None:
            # Evidence was lost earlier in this run: every later item is kept.
            reason = "stopped_" + stopped[:48]
            manifest_append(manifest, {**record, "phase": "outcome", "status": "skipped",
                                       "reason": reason, "bytes": 0, "verified_absent": False})
            outcomes.append({"identity": item.identity, "status": "skipped", "reason": reason,
                             "bytes": 0})
            continue
        if time.monotonic() >= deadline:
            budget_exhausted = True
            break
        try:
            reason = revalidate(item)
        except EvidenceLost as exc:
            stopped = str(exc) or "safety_evidence"
            reason = "stopped_" + stopped[:48]
            manifest_append(manifest, {**record, "phase": "outcome", "status": "skipped",
                                       "reason": reason, "bytes": 0, "verified_absent": False})
            outcomes.append({"identity": item.identity, "status": "skipped", "reason": reason,
                             "bytes": 0})
            continue
        if reason:
            status = "already_absent" if reason == "already_absent" else "skipped"
            manifest_append(manifest, {**record, "phase": "outcome", "status": status,
                                       "reason": reason, "bytes": None,
                                       "verified_absent": status == "already_absent"})
            outcomes.append({"identity": item.identity, "status": status, "reason": reason,
                             "bytes": 0})
            continue
        manifest_append(manifest, {**record, "phase": "intent", "bytes": item.bytes,
                                   "size_state": item.size_state, "category": item.category,
                                   "reason": item.reason, "owner_basis": item.basis,
                                   "trigger": trigger})
        try:
            status, why = _remove(item, run=run, policy=policy, sandbox_home=sandbox_home,
                                  recheck=revalidate)
        except EvidenceLost as exc:
            # Evidence lost under the source lock: record the item as kept
            # (or as what the interrupted removal left) and stop; later items
            # are kept as stopped_<evidence>, never removal failures.
            stopped = str(exc) or "safety_evidence"
            status = getattr(exc, "status", "skipped")
            why = getattr(exc, "reason", "stopped_" + stopped[:48])
            removed_bytes = item.bytes if status == "removed" and isinstance(item.bytes, int) else 0
            manifest_append(manifest, {**record, "phase": "outcome", "status": status,
                                       "reason": why, "bytes": removed_bytes,
                                       "size_state": item.size_state,
                                       "verified_absent": status == "removed",
                                       "at": _now_iso()})
            outcomes.append({"identity": item.identity, "status": status, "reason": why,
                             "bytes": removed_bytes, "size_state": item.size_state})
            continue
        removed_bytes = item.bytes if status == "removed" and isinstance(item.bytes, int) else 0
        manifest_append(manifest, {**record, "phase": "outcome", "status": status, "reason": why,
                                   "bytes": removed_bytes if status == "removed" else 0,
                                   "size_state": item.size_state,
                                   "verified_absent": status in {"removed", "already_absent"},
                                   "at": _now_iso()})
        outcomes.append({"identity": item.identity, "status": status, "reason": why,
                         "bytes": removed_bytes, "size_state": item.size_state})
    return {"outcomes": outcomes, "stopped": stopped, "budget_exhausted": budget_exhausted}


__all__ = ["APPLY_KINDS", "EvidenceLost", "Revalidator", "apply_items", "manifest_append",
           "remove_tree_nofollow"]
