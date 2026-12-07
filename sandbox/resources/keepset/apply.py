"""Host-local executor for the keep-set item kinds the probe does not remove.

Anonymous volumes, image tags, build cache above the cap, ``/tmp`` items,
orphan ``deploy-src/hosts/<project>`` sources, stale ``deploy-src`` admission
locks, unregistered ``runtime/wp-*`` directories, orphan follow work
directories and expired ``runtime/resource-plans`` files (spec 090).
Checkouts and workspace package volumes stay on the shipped
probe executor. Every item is revalidated against fresh evidence right before
its removal, appended to the run's deletion manifest as an intent and then an
outcome, and removed without force: ``docker volume rm`` and ``docker image
rm`` refuse an object in use. Losing safety evidence stops the pass with a
partial outcome; it is never recorded as a removal failure.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from contextlib import AbstractContextManager, ExitStack
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import stat
import time
from typing import Any

from ..reclaim_service import EvidenceLost
from ..workspace_teardown import (PRIVILEGED_REMOVER_EXIT, privileged_remover_source,
                                  remove_tree_nofollow)
from . import evidence as ev
from .policy import (HostCleanupPolicy, KeepSetItem, admission_lock_keep, evidence_digest,
                     expired_plan_keep, hosted_image_keep, hosted_source_keep, orphan_digest,
                     orphan_follow_work_keep, orphan_wp_dir_keep)

SEQ_BASE = 100000
APPLY_KINDS = ("volume", "image", "build_cache", "tmp", "hosted_source", "admission_lock",
               "orphan_wp_dir", "orphan_follow_work", "expired_plan")
# Parent directories, relative to the Sandbox home, of each orphan kind.
ORPHAN_PARENTS = {
    "admission_lock": ("deploy-src",),
    "orphan_wp_dir": ("runtime",),
    "orphan_follow_work": ("runtime", "hosting", "follow", "work"),
    "expired_plan": ("runtime", "resource-plans"),
}
# Kinds whose evidence is local files only: no container engine check, and a
# process-table snapshot younger than ``busy_ttl`` may be reused across them.
LOCAL_KINDS = frozenset({"tmp", "admission_lock", "expired_plan"})
# Kinds under ``deploy-src`` that ``apply_items`` removes under a brief,
# per-item ``item_guard`` (the host reclaim guard), never one held all run.
DEPLOY_SRC_KINDS = frozenset({"hosted_source", "admission_lock"})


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
    unreadable. Each kind reads only the sources it needs.

    Two bounded exceptions for :data:`LOCAL_KINDS` (``/tmp`` items, admission
    locks, expired plans), which have no container evidence: they call
    ``local_safety`` (when given) instead of ``safety``, so no engine call
    runs per file, and with ``busy_ttl > 0`` they reuse a ``busy_paths``
    snapshot taken less than ``busy_ttl`` seconds of ``clock`` ago. The
    default ``busy_ttl`` of 0 reads the process table for every item.
    """

    def __init__(self, *, policy: HostCleanupPolicy, run: ev.Runner, now: Callable[[], float],
                 pins: Callable[[], Mapping[str, Any]],
                 busy_paths: Callable[[], frozenset],
                 safety: Callable[[], str | None],
                 uid: int | None = None, tmp_root: str = "/tmp",
                 sandbox_home: Path | None = None,
                 image_refs: Callable[[], tuple[frozenset, bool]] | None = None,
                 local_safety: Callable[[], str | None] | None = None,
                 busy_ttl: float = 0.0,
                 clock: Callable[[], float] = time.monotonic) -> None:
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
        self.local_safety = local_safety
        self.busy_ttl = max(float(busy_ttl), 0.0)
        self.clock = clock
        self._busy_snapshot: tuple[float, frozenset] | None = None

    def _busy(self, item: KeepSetItem) -> frozenset:
        """Process paths: fresh, or a snapshot younger than ``busy_ttl`` for a local kind."""
        if item.kind in LOCAL_KINDS and self.busy_ttl > 0 and self._busy_snapshot is not None:
            taken, busy = self._busy_snapshot
            age = self.clock() - taken
            if 0 <= age < self.busy_ttl:
                return busy
        # The snapshot's age counts from before the scan started.
        taken = self.clock()
        busy = self.busy_paths()
        self._busy_snapshot = (taken, busy)
        return busy

    def __call__(self, item: KeepSetItem) -> str | None:
        check = (self.local_safety if item.kind in LOCAL_KINDS and self.local_safety is not None
                 else self.safety)
        lost = check()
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
            if item.kind in ORPHAN_PARENTS:
                return self._orphan(item)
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
        if str(path) in self._busy(item):
            return "in_use"
        if not state["walk_complete"]:
            return "activity_unknown"
        newest = state.get("newest_mtime")
        if newest is None or newest > self.now() or self.now() - newest < self.policy.idle_window_seconds:
            return "recent"
        if evidence_digest(state["inode"], newest, state["uid"]) != item.digest:
            return "changed"
        # The removal walk deletes only the (st_dev, st_ino) the plan saw.
        if _planned_identity(item) != (state.get("device"), state.get("inode")):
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


    def _orphan(self, item: KeepSetItem) -> str | None:
        """Fresh evidence for one orphan: its parent, identity, references and idleness."""
        if self.sandbox_home is None:
            return "unsupported_resource_kind"
        path = Path(item.locator)
        parent = ev.contained_dir(self.sandbox_home, *ORPHAN_PARENTS[item.kind])
        if parent is None:
            return "unsafe_path"
        if os.path.normpath(str(path.parent)) != os.path.normpath(str(parent)):
            return "not_direct_child"
        deadline = time.monotonic() + 60
        if item.kind == "admission_lock":
            state = ev.admission_lock_state(self.sandbox_home, path)
        elif item.kind == "expired_plan":
            state = ev.resource_plan_state(path)
        else:
            mounted = ev.mounted_within(self.run, path)
            if mounted is None:
                raise EvidenceLost("mount_table")
            if mounted:
                return "mount"
            state = (ev.orphan_wp_dir_state(self.sandbox_home, path, deadline=deadline)
                     if item.kind == "orphan_wp_dir"
                     else ev.orphan_follow_work_state(self.sandbox_home, path, deadline=deadline))
        if state is None:
            return "already_absent"
        pins, busy, now = self.pins(), self._busy(item), self.now()
        if item.kind == "admission_lock":
            keep = admission_lock_keep(state, self.policy, now=now, pins=pins, in_use=busy, uid=self.uid)
        elif item.kind == "expired_plan":
            keep = expired_plan_keep(state, self.policy, now=now, pins=pins, in_use=busy, uid=self.uid)
        else:
            containers = ev.container_rows(self.run)
            if containers is None:
                raise EvidenceLost("container_engine")
            if item.kind == "orphan_wp_dir":
                keep = orphan_wp_dir_keep(
                    state, containers, self.policy, now=now, pins=pins, in_use=busy,
                    registry_readable=bool(state.get("registry_readable")),
                    leases_readable=bool(state.get("leases_readable")), leases=state.get("leases") or ())
            else:
                keep = orphan_follow_work_keep(state, containers, self.policy, now=now, pins=pins,
                                               in_use=busy,
                                               follows_readable=bool(state.get("follows_readable")))
        if keep:
            return keep
        if orphan_digest(item.kind, state) != item.digest:
            return "changed"
        if _planned_identity(item) != (state.get("device"), state.get("inode")):
            return "changed"
        return None


class _StopAfterItem(EvidenceLost):
    """Evidence lost while removing one item: record ``status``/``reason`` and stop."""

    def __init__(self, evidence: str, status: str, reason: str) -> None:
        super().__init__(evidence)
        self.status = status
        self.reason = reason


def _planned_identity(item: KeepSetItem) -> tuple[int, int] | None:
    """The ``(st_dev, st_ino)`` the plan recorded for a ``/tmp`` item, if any."""
    device, inode = item.extra.get("device"), item.extra.get("inode")
    if (isinstance(device, int) and not isinstance(device, bool)
            and isinstance(inode, int) and not isinstance(inode, bool)):
        return device, inode
    return None


def _privileged_retry(run: ev.Runner, root: str, components: list[str],
                      expected: tuple[int, int]) -> str | None:
    """One ``sudo -n python3 -I`` retry of the same descriptor walk, never ``rm``."""
    spec = json.dumps({"root": root, "components": components, "expected": list(expected)})
    code, _out, _err = run(["sudo", "-n", "python3", "-I", "-c", privileged_remover_source(),
                            spec], 300)
    verdicts = {value: key for key, value in PRIVILEGED_REMOVER_EXIT.items()}
    return verdicts.get(code, "failed")


def _remove_hosted_source(item: KeepSetItem, *, run: ev.Runner, sandbox_home: Path | None,
                          recheck: Callable[[KeepSetItem], str | None] | None = None) -> tuple[str, str]:
    """Remove one orphan hosted source under its source lock (``host apply`` takes it too).

    Under the lock the path is checked again (no symlinked ``deploy-src``,
    ``hosts`` or leaf, canonical path directly under ``deploy-src/hosts``,
    nothing mounted at or below it) and ``recheck`` repeats every reference
    check (records, leases, containers, processes, pins) before anything is
    removed. :class:`EvidenceLost` from ``recheck`` propagates, and so does
    an unreadable mount table (``mount_table``): it stops the run instead of
    skipping only this item. The source's ``(st_dev, st_ino)`` is read under
    the lock before ``recheck``; removal then walks from the trusted home
    through ``deploy-src``, ``hosts`` and the leaf by descriptor with
    ``O_NOFOLLOW`` (:func:`remove_tree_nofollow`, nothing resolved again)
    and removes the leaf only while it is that same inode. A permission
    failure is retried once through ``sudo -n`` with those same components
    and identity, never a recursive ``rm``.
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
        # The identity validated under the lock; the walk removes only this
        # directory, reached again from the trusted home by descriptor.
        try:
            info = path.lstat()
        except FileNotFoundError:
            return "already_absent", "already_absent"
        except OSError:
            return "skipped", "unsafe_path"
        expected = (info.st_dev, info.st_ino)
        if recheck is not None:
            reason = recheck(item)
            if reason:
                return ("already_absent", "already_absent") if reason == "already_absent" \
                    else ("skipped", reason)
        root = str(sandbox_home)
        components = ["deploy-src", "hosts", project]
        try:
            verdict = remove_tree_nofollow(root, components, expected, mounts)
        except PermissionError:
            # Container-written files are root-owned: one non-interactive
            # retry with the same no-follow, one-device, same-inode walk.
            verdict = _privileged_retry(run, root, components, expected)
        except OSError:
            verdict = "failed"
        if verdict == "changed":
            return "skipped", "changed"
        if verdict == "mount":
            return "failed", "mount_inside_source"
        gone = not (path.exists() or path.is_symlink())
        if verdict == "absent":
            return ("already_absent", "already_absent") if gone else ("skipped", "changed")
        if verdict == "mount_table":
            raise _StopAfterItem("mount_table", "removed" if gone else "failed",
                                 "removed" if gone else "partial_removal_detected")
        return ("removed", "removed") if gone else ("failed", "partial_removal_detected")
    finally:
        os.close(descriptor)


def _remove_tmp(item: KeepSetItem, *, run: ev.Runner) -> tuple[str, str]:
    """Remove one direct ``/tmp`` child by descriptor, never across a link or mount.

    The walk starts at the item's ``/tmp`` parent, opens the leaf with
    ``O_NOFOLLOW`` and removes it only while its ``(st_dev, st_ino)`` is the
    one the plan recorded and revalidation confirmed. An unreadable mount
    table stops the run before anything is removed.
    """
    path = Path(item.locator)
    expected = _planned_identity(item)
    if expected is None:
        return "skipped", "changed"
    mounts = ev.mount_targets(run)
    if mounts is None:
        raise EvidenceLost("mount_table")
    if ev.mounted_within(run, path, mounts=mounts):
        return "skipped", "mount"
    try:
        verdict = remove_tree_nofollow(str(path.parent), [path.name], expected, mounts)
    except OSError:
        verdict = "failed"
    if verdict == "absent":
        return "already_absent", "already_absent"
    if verdict == "changed":
        return "skipped", "changed"
    if verdict == "mount":
        return "failed", "mount_inside_tmp_item"
    if verdict == "mount_table":
        raise _StopAfterItem("mount_table", "failed", "mount_table_unreadable")
    if verdict is None and not (path.exists() or path.is_symlink()):
        return "removed", "removed"
    return "failed", "partial_removal_detected"


_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
_LOCK_FLAGS = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)


def _open_parent(sandbox_home: Path, parts: tuple[str, ...]) -> int:
    """``<home>/<parts>`` by descriptor: the trusted home as given, then each part ``O_NOFOLLOW``."""
    descriptor = os.open(str(sandbox_home), os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_CLOEXEC", 0))
    try:
        for part in parts:
            child = os.open(part, _DIR_FLAGS, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


def _try_locks(sandbox_home: Path, parts: tuple[str, ...], names: tuple[str, ...]) -> list[int] | None:
    """Take each lock file under ``<home>/<parts>`` exclusively without waiting.

    The files are the ones their owners lock (created the same way, 0600).
    Returns the held descriptors, ``[]`` when the lock directory does not
    exist (nothing ever locked there), and None when one is held elsewhere.
    Raises OSError when a lock cannot be opened safely.
    """
    try:
        parent = _open_parent(sandbox_home, parts)
    except FileNotFoundError:
        return []
    held: list[int] = []
    try:
        for name in names:
            descriptor = os.open(name, _LOCK_FLAGS, 0o600, dir_fd=parent)
            held.append(descriptor)
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise OSError("lock is not a regular file")
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                for fd in held:
                    os.close(fd)
                return None
    except BaseException:
        for fd in held:
            os.close(fd)
        raise
    finally:
        os.close(parent)
    return held


def _remove_admission_lock(item: KeepSetItem, *, sandbox_home: Path | None) -> tuple[str, str]:
    """Unlink one stale ``deploy-src`` admission lock while holding it.

    ``deploy-src`` is opened ``O_NOFOLLOW`` and the lock ``O_RDWR | O_NOFOLLOW``
    from it; the file must be this user's regular file at the planned inode.
    A lock someone holds is never unlinked (``active_lock``). Under the lock
    the name must still point at that inode and no ``deploy-src`` entry may
    hash to its digest; only then is it unlinked from the parent descriptor.
    A guard that opened the old inode fails its own same-inode check after.
    """
    if sandbox_home is None:
        return "skipped", "unsupported_resource_kind"
    expected = _planned_identity(item)
    name = Path(item.locator).name
    match = ev.ADMISSION_LOCK.fullmatch(name)
    deploy = ev.contained_dir(sandbox_home, "deploy-src")
    if expected is None:
        return "skipped", "changed"
    if match is None or deploy is None:
        return "skipped", "unsafe_path"
    try:
        parent = _open_parent(sandbox_home, ("deploy-src",))
    except FileNotFoundError:
        return "already_absent", "already_absent"
    except OSError:
        return "skipped", "unsafe_path"
    try:
        try:
            descriptor = os.open(name, os.O_RDWR | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0)
                                 | getattr(os, "O_CLOEXEC", 0), dir_fd=parent)
        except FileNotFoundError:
            return "already_absent", "already_absent"
        except OSError:
            return "skipped", "unsafe_path"
        try:
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode):
                return "skipped", "not_a_regular_file"
            if info.st_uid != os.geteuid():
                return "skipped", "not_owned"
            if (info.st_dev, info.st_ino) != expected:
                return "skipped", "changed"
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return "skipped", "active_lock"
            except OSError:
                return "skipped", "lock_unavailable"
            try:
                named = os.stat(name, dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                return "already_absent", "already_absent"
            if (named.st_dev, named.st_ino) != expected:
                return "skipped", "changed"
            try:
                present = ev.admission_lock_has_checkout(deploy, match.group("digest"),
                                                         names=os.listdir(parent))
            except OSError:
                return "skipped", "deployment_root_unreadable"
            if present:
                return "skipped", "checkout_present"
            try:
                os.unlink(name, dir_fd=parent)
            except FileNotFoundError:
                return "already_absent", "already_absent"
            except OSError:
                return "failed", "cleanup_failed"
        finally:
            os.close(descriptor)
        try:
            os.stat(name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            return "removed", "removed"
        return "failed", "partial_removal_detected"
    finally:
        os.close(parent)


def _remove_expired_plan(item: KeepSetItem, *, sandbox_home: Path | None,
                         recheck: Callable[[KeepSetItem], str | None] | None) -> tuple[str, str]:
    """Unlink one expired plan file under the plan store's lock, at the planned inode."""
    if sandbox_home is None:
        return "skipped", "unsupported_resource_kind"
    expected = _planned_identity(item)
    if expected is None:
        return "skipped", "changed"
    name = Path(item.locator).name
    parts = ORPHAN_PARENTS["expired_plan"]
    try:
        held = _try_locks(sandbox_home, parts, (".lock",))
    except OSError:
        return "skipped", "plan_store_lock_unavailable"
    if held is None:
        return "skipped", "plan_store_busy"
    try:
        try:
            parent = _open_parent(sandbox_home, parts)
        except FileNotFoundError:
            return "already_absent", "already_absent"
        except OSError:
            return "skipped", "unsafe_path"
        try:
            # Under the store lock no cleanup can begin this plan: check again.
            if recheck is not None:
                reason = recheck(item)
                if reason:
                    return ("already_absent", "already_absent") if reason == "already_absent" \
                        else ("skipped", reason)
            try:
                descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0),
                                     dir_fd=parent)
            except FileNotFoundError:
                return "already_absent", "already_absent"
            except OSError:
                return "skipped", "unsafe_path"
            try:
                info = os.fstat(descriptor)
            finally:
                os.close(descriptor)
            if not stat.S_ISREG(info.st_mode):
                return "skipped", "not_a_regular_file"
            if info.st_uid != os.geteuid():
                return "skipped", "not_owned"
            try:
                named = os.stat(name, dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                return "already_absent", "already_absent"
            if {(info.st_dev, info.st_ino), (named.st_dev, named.st_ino)} != {expected}:
                return "skipped", "changed"
            try:
                os.unlink(name, dir_fd=parent)
            except FileNotFoundError:
                return "already_absent", "already_absent"
            except OSError:
                return "failed", "cleanup_failed"
            try:
                os.stat(name, dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                return "removed", "removed"
            return "failed", "partial_removal_detected"
        finally:
            os.close(parent)
    finally:
        for descriptor in held:
            os.close(descriptor)


def _remove_orphan_dir(item: KeepSetItem, *, run: ev.Runner, sandbox_home: Path | None,
                       recheck: Callable[[KeepSetItem], str | None] | None) -> tuple[str, str]:
    """Remove an unregistered ``runtime/wp-*`` or an orphan follow work directory.

    A ``wp-*`` directory is removed holding the instance registry lock
    (``runtime/registry.lock``, without waiting), so no instance can be
    registered under its name meanwhile, and ``recheck`` repeats every check
    (registry, leases, containers, processes, pins) under it. A follow work
    directory is removed holding that follow's ``.state`` and ``.apply``
    locks, so no follow add or attempt runs meanwhile, and its declaration
    must still be absent. Then, as for an orphan hosted source: the path,
    the mount table and the planned ``(st_dev, st_ino)`` are checked and the
    directory is removed by descriptor from the Sandbox home with
    ``O_NOFOLLOW`` (:func:`remove_tree_nofollow`), with one ``sudo -n python3
    -I`` retry of the same walk for container-written files, never ``rm``.
    """
    if sandbox_home is None:
        return "skipped", "unsupported_resource_kind"
    expected = _planned_identity(item)
    if expected is None:
        return "skipped", "changed"
    parts = ORPHAN_PARENTS[item.kind]
    path = Path(item.locator)
    name = path.name
    follow = item.kind == "orphan_follow_work"
    if (not (ev.FOLLOW_NAME if follow else ev.WP_DIR).fullmatch(name)
            or os.path.normpath(str(path.parent)) != os.path.normpath(str(Path(sandbox_home).joinpath(*parts)))):
        return "skipped", "unsafe_path"
    try:
        if follow:
            held = _try_locks(sandbox_home, ("runtime", "hosting", "follow", "locks"),
                              tuple(name + suffix for suffix in ev.FOLLOW_LOCK_SUFFIXES))
        else:
            held = _try_locks(sandbox_home, ("runtime",), ("registry.lock",))
    except OSError:
        return "skipped", "lock_unavailable"
    if held is None:
        return "skipped", "follow_lock_held" if follow else "registry_busy"
    try:
        if not path.exists() and not path.is_symlink():
            return "already_absent", "already_absent"
        if ev.contained_dir(sandbox_home, *parts, name) is None:
            return "skipped", "unsafe_path"
        mounts = ev.mount_targets(run)
        if mounts is None:
            raise EvidenceLost("mount_table")
        if ev.mounted_within(run, path, mounts=mounts):
            return "skipped", "mount"
        try:
            info = path.lstat()
        except FileNotFoundError:
            return "already_absent", "already_absent"
        except OSError:
            return "skipped", "unsafe_path"
        if (info.st_dev, info.st_ino) != expected:
            return "skipped", "changed"
        if follow:
            # This follow's locks are ours now (every other holder is
            # excluded); its declaration must still be absent.
            declared, readable = ev.follow_declared(sandbox_home)
            if not readable:
                return "skipped", "follows_unreadable"
            if name in declared:
                return "skipped", "follow_declared"
        elif recheck is not None:
            reason = recheck(item)
            if reason:
                return ("already_absent", "already_absent") if reason == "already_absent" \
                    else ("skipped", reason)
        root = str(sandbox_home)
        components = [*parts, name]
        try:
            verdict = remove_tree_nofollow(root, components, expected, mounts)
        except PermissionError:
            verdict = _privileged_retry(run, root, components, expected)
        except OSError:
            verdict = "failed"
        if verdict == "changed":
            return "skipped", "changed"
        if verdict == "mount":
            return "failed", "mount_inside_directory"
        gone = not (path.exists() or path.is_symlink())
        if verdict == "absent":
            return ("already_absent", "already_absent") if gone else ("skipped", "changed")
        if verdict == "mount_table":
            raise _StopAfterItem("mount_table", "removed" if gone else "failed",
                                 "removed" if gone else "partial_removal_detected")
        return ("removed", "removed") if gone else ("failed", "partial_removal_detected")
    finally:
        for descriptor in held:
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
        return _remove_tmp(item, run=run)
    elif item.kind == "admission_lock":
        return _remove_admission_lock(item, sandbox_home=sandbox_home)
    elif item.kind == "expired_plan":
        return _remove_expired_plan(item, sandbox_home=sandbox_home, recheck=recheck)
    elif item.kind in ("orphan_wp_dir", "orphan_follow_work"):
        return _remove_orphan_dir(item, run=run, sandbox_home=sandbox_home, recheck=recheck)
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
                trigger: str = "scheduled_routine", sandbox_home: Path | None = None,
                item_guard: Callable[[KeepSetItem], AbstractContextManager[bool]] | None = None
                ) -> dict:
    """Revalidate and remove each item; never raises for one item's failure.

    ``item_guard``, when given, is entered around one item's revalidation
    and removal (``None`` for kinds it does not cover); an item whose guard
    is not acquired is skipped as ``host_reclaim_busy`` and the pass goes on.
    """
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
        with ExitStack() as hold:
            guard = item_guard(item) if item_guard is not None else None
            if guard is not None and not hold.enter_context(guard):
                # Someone holds the reclaim guard (a checkout publication):
                # keep this item and go on with the rest of the pass.
                manifest_append(manifest, {**record, "phase": "outcome", "status": "skipped",
                                           "reason": "host_reclaim_busy", "bytes": None,
                                           "verified_absent": False})
                outcomes.append({"identity": item.identity, "status": "skipped",
                                 "reason": "host_reclaim_busy", "bytes": 0})
                continue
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


__all__ = ["APPLY_KINDS", "DEPLOY_SRC_KINDS", "LOCAL_KINDS", "ORPHAN_PARENTS", "EvidenceLost", "Revalidator", "apply_items", "manifest_append",
           "remove_tree_nofollow"]
