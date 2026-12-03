"""Host-local executor for the keep-set item kinds the probe does not remove.

Anonymous volumes, image tags, build cache above the cap and ``/tmp`` items
(spec 090). Checkouts and workspace package volumes stay on the shipped
probe executor. Every item is revalidated against fresh evidence right before
its removal, appended to the run's deletion manifest as an intent and then an
outcome, and removed without force: ``docker volume rm`` and ``docker image
rm`` refuse an object in use. Losing safety evidence stops the pass with a
partial outcome; it is never recorded as a removal failure.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import time
from typing import Any

from ..reclaim_service import EvidenceLost
from . import evidence as ev
from .policy import HostCleanupPolicy, KeepSetItem, evidence_digest

SEQ_BASE = 100000
APPLY_KINDS = ("volume", "image", "build_cache", "tmp")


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
    """Fresh, per-item checks. Returns ``None`` to remove or a skip reason."""

    def __init__(self, *, policy: HostCleanupPolicy, run: ev.Runner, now: Callable[[], float],
                 pins: Callable[[], Mapping[str, Any]],
                 busy_paths: Callable[[], frozenset],
                 safety: Callable[[], str | None],
                 uid: int | None = None, tmp_root: str = "/tmp") -> None:
        self.policy = policy
        self.run = run
        self.now = now
        self.pins = pins
        self.busy_paths = busy_paths
        self.safety = safety
        self.uid = os.getuid() if uid is None else uid
        self.tmp_root = os.path.normpath(tmp_root)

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


def _remove(item: KeepSetItem, *, run: ev.Runner, policy: HostCleanupPolicy) -> tuple[str, str]:
    if item.kind == "volume":
        code, _out, err = run(["docker", "volume", "rm", item.locator], 60)
    elif item.kind == "image":
        code, _out, err = run(["docker", "image", "rm", item.locator], 120)
    elif item.kind == "build_cache":
        cap = f"{int(policy.build_cache_cap_bytes)}b"
        code, _out, err = run(["docker", "buildx", "prune", "-f", "--max-used-space", cap], 900)
        if code != 0 and code != 124 and "unknown flag" in str(err).lower():
            code, _out, err = run(["docker", "builder", "prune", "-f", "--keep-storage", cap], 900)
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
                trigger: str = "scheduled_routine") -> dict:
    """Revalidate and remove each item; never raises for one item's failure."""
    outcomes: list[dict] = []
    stopped = None
    budget_exhausted = False
    for index, item in enumerate(items):
        if item.kind not in APPLY_KINDS or item.decision != "remove":
            continue
        seq = SEQ_BASE + index
        if time.monotonic() >= deadline:
            budget_exhausted = True
            break
        try:
            reason = revalidate(item)
        except EvidenceLost as exc:
            stopped = str(exc) or "safety_evidence"
            break
        record = {"schema": 1, "run_id": run_id, "seq": seq, "path": item.locator,
                  "kind": item.kind, "identity": item.identity, "at": _now_iso()}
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
        status, why = _remove(item, run=run, policy=policy)
        removed_bytes = item.bytes if status == "removed" and isinstance(item.bytes, int) else 0
        manifest_append(manifest, {**record, "phase": "outcome", "status": status, "reason": why,
                                   "bytes": removed_bytes if status == "removed" else 0,
                                   "size_state": item.size_state,
                                   "verified_absent": status in {"removed", "already_absent"},
                                   "at": _now_iso()})
        outcomes.append({"identity": item.identity, "status": status, "reason": why,
                         "bytes": removed_bytes, "size_state": item.size_state})
    return {"outcomes": outcomes, "stopped": stopped, "budget_exhausted": budget_exhausted}


__all__ = ["APPLY_KINDS", "EvidenceLost", "Revalidator", "apply_items", "manifest_append"]
