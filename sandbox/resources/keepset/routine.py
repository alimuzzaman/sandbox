"""Keep-set orchestration shared by the routine, the preview and the one-time apply.

One plan per invocation (spec 090):

1. host-local evidence: Docker objects, process paths (every user's through
   ``sudo -n`` when allowed, else this uid's), ``/tmp``, pins, hosted-site and
   lease records, and the ``deploy-src/hosts`` sources;
2. the probe plan (safe tier) with a :class:`KeepSetContext` built from the
   probe's own inventory, so pins, processes and git state keep checkouts;
3. host-local selection of anonymous volumes, image tags, build cache,
   ``/tmp`` items, orphan hosted sources, stale ``deploy-src`` admission
   locks, unregistered ``runtime/wp-*`` and orphan follow work directories
   and expired plan files (:func:`policy.select`);
4. apply, unless safety evidence is missing: the probe executor for
   checkouts, workspace volumes and runtime artifacts (one item per host
   run, each revalidated against freshly read evidence just before it is
   submitted; a workspace's stack is held to the exact members checked),
   then the host-local executor, each item revalidated the same way;
5. whole-disk attribution of the end state for the run record.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import secrets
import stat
import time
from typing import Any

from .. import reclaim as tier_policy
from ..reclaim_service import EvidenceLost
from . import evidence as ev
from . import policy as kp
from .apply import DEPLOY_SRC_KINDS, Revalidator, apply_items, manifest_append

PREVIEW_DIR = "previews"
# A keep-set plan is executable only through this module (ReclaimService.plan).
EXECUTION_PURPOSE = "keep_set"
# Bound on one ``sudo -n`` /proc scan made while revalidating one item.
REVALIDATION_SCAN_SECONDS = 30.0
# How long one /proc scan may be reused across consecutive /tmp items,
# admission locks and expired plans (real monotonic seconds). Each removal
# still checks the item's own inode, ownership, idleness and lock.
BUSY_SNAPSHOT_SECONDS = 2.0
PREVIEW_TTL_SECONDS = 24 * 3600
_MAX_PREVIEW_BYTES = 16 * 1024 * 1024
_PLAN_ID = __import__("re").compile(r"^[A-Za-z0-9_-]{8,128}$")


@dataclass
class HostEnv:
    """Everything the keep-set pass reads from the host, injectable for tests."""

    sandbox_home: Path
    run: ev.Runner = ev.default_run
    proc_root: str = "/proc"
    tmp_root: str = "/tmp"
    uid: int = field(default_factory=os.getuid)
    user_home: Path = field(default_factory=Path.home)
    homes_root: Path = Path("/home")
    wall: Callable[[], float] = time.time
    monotonic: Callable[[], float] = time.monotonic
    docker_remote_only: bool | None = None
    privileged: bool | None = None
    capacity: Callable[[], dict | None] = ev.capacity

    @property
    def runtime(self) -> Path:
        return self.sandbox_home / "runtime"

    @property
    def store_root(self) -> Path:
        return self.runtime / "resources" / "cleanup-routine"

    @classmethod
    def from_host(cls, runtime: Path | None = None) -> "HostEnv":
        from ..host_guard import host_runtime

        runtime = Path(runtime or host_runtime())
        return cls(sandbox_home=runtime.parent)


def _candidate_digest(item: Mapping[str, Any]) -> str:
    """Same canonical form as :meth:`ReclaimCandidate.evidence_digest`."""
    mtime = item.get("mtime")
    canonical = "\n".join((
        str(item.get("kind") or ""), str(item.get("locator") or ""),
        str(item.get("class") or ""), str(item.get("reason") or ""),
        "" if mtime is None else f"{float(mtime):.0f}",
    ) + tuple(
        str(entry.get("id")) + ":" + str(entry.get("fingerprint"))
        for entry in item.get("remove_containers") or () if isinstance(entry, Mapping)
    ))
    return hashlib.sha256(canonical.encode()).hexdigest()


def _approval_digest(item: Mapping[str, Any], docker: Mapping[str, Any]) -> str:
    """The digest an approval binds to: the candidate's, plus a package volume's evidence.

    For a standalone volume the creation time, labels and mountpoint join
    the digest, so a volume removed and created again under the approved
    name since the preview is ``changed``.
    """
    digest = _candidate_digest(item)
    if item.get("kind") != "volume":
        return digest
    evidence = package_volume_evidence(docker).get(str(item.get("locator") or ""))
    return hashlib.sha256(f"{digest}\n{evidence}".encode()).hexdigest()


def _container_identities(item: Mapping[str, Any]) -> list[str]:
    ids = [str(value) for value in item.get("stop_containers") or () if value]
    ids += [str(entry.get("id")) for entry in item.get("remove_containers") or ()
            if isinstance(entry, Mapping) and entry.get("id")]
    return ["container:" + value for value in dict.fromkeys(ids)]


def _bound_ids(item: Mapping[str, Any]) -> list[str]:
    return [value.split(":", 1)[1] for value in _container_identities(item)]


def _stray_ids(item: Mapping[str, Any]) -> list[str]:
    return [str(entry.get("id")) for entry in item.get("remove_containers") or ()
            if isinstance(entry, Mapping) and entry.get("id")]


def _package_volume_row(docker: Mapping[str, Any], name: str) -> Mapping[str, Any] | None:
    if not docker.get("complete"):
        return None
    return next((volume for volume in docker.get("volumes") or ()
                 if isinstance(volume, Mapping) and volume.get("name") == name), None)


def _package_volume_keep(name: str, docker: Mapping[str, Any], policy: kp.HostCleanupPolicy,
                         pins: Mapping[str, Any], now: float) -> str | None:
    """Keep reason for a workspace package volume from the planning snapshot.

    Ownership, labels, co-tenants, pins and attachment, then idleness: its
    creation time (required) and data mtime (when measured) must be older
    than the idle window, so a volume just created under a reused name stays.
    """
    row = _package_volume_row(docker, name)
    if row is None:
        return "volume_evidence_missing"
    users = [str(container.get("id")) for container in docker.get("containers") or ()
             if isinstance(container, Mapping) and any(
                 mount.get("type") == "volume" and mount.get("name") == name
                 for mount in container.get("mounts") or () if isinstance(mount, Mapping))]
    return (kp.package_volume_keep(name, row.get("labels"), users, policy, pins)
            or kp.package_volume_idle_keep(row.get("created_at"), row.get("data_mtime"), now,
                                           policy.idle_window_seconds))


def package_volume_evidence(docker: Mapping[str, Any]) -> dict[str, str | None]:
    """Evidence digest per workspace package volume in a planning snapshot."""
    return {str(row.get("name")): kp.package_volume_evidence(row)
            for row in (docker.get("volumes") or () if docker.get("complete") else ())
            if isinstance(row, Mapping)
            and tier_policy.WORKSPACE_VOLUME_PATTERN.fullmatch(str(row.get("name") or ""))}


def _kept_counts(rows: Iterable[Mapping[str, Any]]) -> dict[str, dict[str, int]]:
    summary: dict[str, dict[str, int]] = {}
    for row in rows:
        reason = str(row.get("reason") or "kept")[:64]
        bucket = summary.setdefault(reason, {"count": 0, "bytes": 0, "unmeasured": 0})
        bucket["count"] += 1
        size = row.get("bytes")
        if isinstance(size, int) and not isinstance(size, bool):
            bucket["bytes"] += size
        else:
            bucket["unmeasured"] += 1
    return dict(sorted(summary.items()))


@dataclass
class KeepSetRun:
    """The result of one keep-set planning pass."""

    policy: kp.HostCleanupPolicy
    missing: list[str]
    planned: dict
    block: dict
    docker: dict
    tmp: dict
    pins: dict
    busy: frozenset
    host_plan: kp.KeepSetPlan | None
    git_cache: dict = field(default_factory=dict)

    @property
    def probe_data(self) -> dict:
        return self.planned.get("data") or {}

    @property
    def probe_candidates(self) -> list[dict]:
        return [item for item in self.probe_data.get("candidates") or () if isinstance(item, Mapping)]

    @property
    def complete(self) -> bool:
        return not self.missing


def dirty_deploy_src_reapable(env: HostEnv, policy: kp.HostCleanupPolicy | None,
                              path: str) -> bool:
    """Whether the host's opt-in lets an ``uncommitted`` checkout at ``path`` go.

    Off unless ``reap_dirty_deploy_src_after`` is set. Only for a checkout
    that is a direct, non-symlink child of ``deploy-src`` (never ``hosts``),
    whose activity time (``.git`` ignored) is readable, not in the future,
    and older than both the idle window and the opt-in age. The caller must
    already have read the git state as ``uncommitted``, which means ``HEAD``
    is the materialized commit with no stash and no local commits;
    ``unpushed`` and ``unverifiable`` are never relaxed.
    """
    after = policy.reap_dirty_deploy_src_after_seconds if policy is not None else None
    if not after or not path:
        return False
    try:
        root = os.path.realpath(env.sandbox_home / "deploy-src")
        if os.path.islink(path):
            return False
        canonical = os.path.realpath(path)
        lexical_parent = os.path.realpath(os.path.dirname(os.path.abspath(path)))
    except (OSError, ValueError):
        return False
    name = os.path.basename(canonical)
    if (os.path.dirname(canonical) != root or lexical_parent != root
            or not name or name == tier_policy.HOSTS_ENTRY):
        return False
    stamp = ev.activity_mtime(canonical)
    now = env.wall()
    if stamp is None or stamp > now:
        return False
    return now - stamp >= max(policy.idle_window_seconds, after)


def _git_keep(env: HostEnv, cache: dict, deadline: float,
              policy: kp.HostCleanupPolicy | None = None) -> Callable[[Any, bool], str | None]:
    def check(entry, _finished: bool) -> str | None:
        # FR-002/FR-012: uncommitted (tracked or untracked), unpushed or
        # unverifiable work keeps a checkout, a finished job's workspace too;
        # FR-012 only lets that workspace's recent mtime and its own stack's
        # containers stop protecting it. The host's opt-in
        # ``reap_dirty_deploy_src_after`` relaxes ``uncommitted`` alone, for
        # long-idle deploy-src checkouts (dirty_deploy_src_reapable).
        path = str(getattr(entry, "path", "") or "")
        if path not in cache:
            if env.monotonic() >= deadline:
                return "unverifiable"
            cache[path] = ev.git_state(path, env.run)
        state, _detail = cache[path]
        if state == "clean":
            return None
        if state == "uncommitted" and dirty_deploy_src_reapable(env, policy, path):
            return None
        return state
    return check


def _missing_from_block(block: Mapping[str, Any], data: Mapping[str, Any]) -> list[str]:
    missing: list[str] = []
    engine = data.get("engine_complete", tier_policy._engine_complete(block))
    if engine is not True:
        reason = block.get("reason")
        missing.append("job_ledger" if reason == "lifecycle_evidence_unavailable" else "container_engine")
    if data.get("deployment_inventory_complete", tier_policy._deployment_inventory_complete(block)) is not True \
            or block.get("truncated"):
        missing.append("workspace_ownership")
    elif block.get("index_available") is False:
        missing.append("workspace_index")
    return missing


def plan_keepset(service, policy: kp.HostCleanupPolicy, env: HostEnv, *,
                 budget_seconds: float, only_locators: Iterable[str] | None = None,
                 persist: bool = True) -> KeepSetRun:
    """Collect evidence and plan every general pass; removes nothing.

    The probe plan is saved only when ``persist`` is true and no safety
    evidence is missing, and only as a keep-set plan that ordinary tier
    cleanup refuses (spec 090): a preview never leaves an executable plan.
    """
    started = env.monotonic()
    now = env.wall()
    docker = ev.docker_objects(env.run, now=now, remote_only=env.docker_remote_only)
    busy, processes_ok, _reason = ev.process_paths(
        env.proc_root, uid=env.uid, run=env.run,
        timeout=max(min(ev.PROCESS_SCAN_TIMEOUT, budget_seconds / 4), 1.0))
    tmp = ev.tmp_items(env.tmp_root, uid=env.uid, budget_seconds=min(60.0, budget_seconds / 10))
    pins, pins_ok = ev.read_pins(env.store_root)
    sources = ev.hosted_sources(env.sandbox_home, budget_seconds=min(120.0, budget_seconds / 10))
    references = ev.hosted_references(env.sandbox_home)
    orphans = ev.host_orphans(env.sandbox_home, uid=env.uid,
                              budget_seconds=min(120.0, budget_seconds / 10))
    missing: list[str] = []
    if not docker.get("complete"):
        missing.append("container_engine")
    if not ev.hosted_registry_readable(env.sandbox_home):
        missing.append("hosted_site_registry")
    if not ev.lease_records_readable(env.sandbox_home):
        missing.append("lease_records")
    if not processes_ok:
        missing.append("process_table")
    if not pins_ok:
        missing.append("pins")
    hosted_refs, hosted_config_ok = ev.hosted_image_refs(env.sandbox_home)
    seen: dict[str, Any] = {}
    git_cache: dict = {}
    git_deadline = started + budget_seconds * 0.8

    def hook(block, _capacity):
        seen["block"] = block
        names: dict[str, str] = {}
        for entry in block.get("entries") or ():
            if not isinstance(entry, Mapping):
                continue
            name, path = str(entry.get("name") or ""), str(entry.get("path") or "")
            if name in pins:
                names[name] = "pinned"
            elif path and (path in busy or os.path.realpath(path) in busy):
                names[name] = "in_use"
        for volume in block.get("volumes") or ():
            name = str((volume or {}).get("name") or "")
            if name in pins:
                names[name] = "pinned"
            elif tier_policy.WORKSPACE_VOLUME_PATTERN.fullmatch(name):
                # A standalone package volume passes the same ownership,
                # label, co-tenant, pin and attachment checks as a host-local
                # volume removal; without engine evidence it is kept.
                reason = _package_volume_keep(name, docker, policy, pins, now)
                if reason:
                    names[name] = reason
        for scratch in block.get("scratch") or ():
            name = str((scratch or {}).get("name") or "")
            if name in pins:
                names[name] = "pinned"
            elif str((scratch or {}).get("path") or "") in busy:
                names[name] = "in_use"
        seen["missing"] = _missing_from_block(block, {})
        activity: dict[str, float] = {}
        for entry in block.get("entries") or ():
            if not isinstance(entry, Mapping):
                continue
            stamp, path = entry.get("mtime"), str(entry.get("path") or "")
            if (isinstance(stamp, (int, float)) and not isinstance(stamp, bool) and path
                    and now - stamp < policy.idle_window_seconds):
                quiet = ev.activity_mtime(path)
                if quiet is not None and quiet < stamp:
                    activity[str(entry.get("name"))] = quiet
        return tier_policy.KeepSetContext(
            window_seconds=policy.idle_window_seconds, kept_names=names,
            check=_git_keep(env, git_cache, git_deadline, policy), activity_mtimes=activity,
        )

    try:
        planned = service.plan(
            "safe", budget_seconds=max(budget_seconds * 0.6, 1.0),
            keep_set=None, block_hook=hook, execution_purpose=EXECUTION_PURPOSE,
            persist=lambda: persist and not missing and not seen.get("missing"),
            **({"only_locators": tuple(only_locators)} if only_locators is not None else {}),
        )
    except Exception:
        planned = {"ok": False, "error": {"code": "plan_failed"}}
    block = dict(seen.get("block") or {})
    if not planned.get("ok"):
        missing.append("probe_plan")
    else:
        missing += _missing_from_block(block, planned.get("data") or {})
    present = [str(entry.get("name")) for entry in block.get("entries") or ()
               if isinstance(entry, Mapping) and entry.get("name")]
    host_plan = kp.select(
        {"docker": docker, "tmp": tmp, "hosted_sources": sources, "hosted_references": references,
         **orphans}, policy, now=now, pins=pins, in_use_paths=busy,
        present_entries=present, hosted_image_refs=hosted_refs,
        hosted_config_complete=hosted_config_ok,
    )
    return KeepSetRun(policy, list(dict.fromkeys(missing)), planned, block, docker, tmp,
                      pins, busy, host_plan, git_cache)


# --------------------------------------------------------------------------
# revalidation of probe candidates (checkouts, workspace volumes, runtime)
# --------------------------------------------------------------------------

def _safety_check(env: HostEnv, *, engine: bool = True) -> Callable[[], str | None]:
    """Shared safety sources; ``engine=False`` skips the container engine
    call for kinds whose evidence is local files only (``apply.LOCAL_KINDS``)."""
    def check() -> str | None:
        if engine:
            code, _out, _err = env.run(["docker", "version", "--format", "{{.Server.Version}}"], 30)
            if code != 0:
                return "container_engine"
        if not ev.hosted_registry_readable(env.sandbox_home):
            return "hosted_site_registry"
        if not ev.lease_records_readable(env.sandbox_home):
            return "lease_records"
        return None
    return check


def _fresh_busy(env: HostEnv, deadline: float) -> frozenset:
    """This moment's process paths; a scan that is incomplete stops the run.

    The ``sudo -n`` scan is bounded by what is left of the run's budget
    (at most :data:`REVALIDATION_SCAN_SECONDS`), never a fixed minute.
    """
    timeout = max(min(deadline - env.monotonic(), REVALIDATION_SCAN_SECONDS), 1.0)
    busy, complete, _reason = ev.process_paths(env.proc_root, uid=env.uid, run=env.run,
                                               timeout=timeout)
    if not complete:
        raise EvidenceLost("process_table")
    return busy


def stack_identities(stack: Mapping[str, Any], item: Mapping[str, Any]) -> dict[str, list[str]]:
    """Identities of a workspace's stack: its project members plus bound containers."""
    containers = [str(row.get("id")) for row in stack.get("containers") or () if row.get("id")]
    containers += [value.split(":", 1)[1] for value in _container_identities(item)]
    return {
        "containers": ["container:" + value for value in dict.fromkeys(containers)],
        "volumes": ["stack_volume:" + str(row.get("name")) for row in stack.get("volumes") or ()],
        "networks": ["network:" + str(row.get("id")) for row in stack.get("networks") or ()],
    }


def stack_protection(stack: Mapping[str, Any], policy: kp.HostCleanupPolicy | None,
                     pins: Mapping[str, Any], bound: Iterable[Mapping[str, Any]] = ()) -> str | None:
    """Why a workspace's stack must stay whole: a pinned, co-tenant or shared member.

    Every Compose container, volume and network of the stack, and every
    container ``bound`` to the checkout (the planned strays included), is
    checked against the pins and the declared co-tenants: container globs,
    network names, Docker labels and Compose projects.
    """
    for row in list(stack.get("containers") or ()) + list(bound):
        ident, name = str(row.get("id") or ""), str(row.get("name") or "")
        if any(value in pins for value in (ident, name, f"container:{ident}", f"container:{name}")
               if value and not value.endswith(":")):
            return "stack_pinned"
        if policy is not None and policy.cotenant_for_container(name, row.get("labels")):
            return "stack_cotenant"
    for row in stack.get("volumes") or ():
        name = str(row.get("name") or "")
        if name in pins or f"volume:{name}" in pins or f"stack_volume:{name}" in pins:
            return "stack_pinned"
        if policy is not None and policy.cotenant_for_volume(name, row.get("labels")):
            return "stack_cotenant"
        if row.get("outside_users"):
            return "stack_volume_shared"
    for row in stack.get("networks") or ():
        ident, name = str(row.get("id") or ""), str(row.get("name") or "")
        if any(value in pins for value in (ident, name, f"network:{ident}", f"network:{name}")
               if value and not value.endswith(":")):
            return "stack_pinned"
        if policy is not None and policy.cotenant_for_network(name, row.get("labels")):
            return "stack_cotenant"
        if row.get("outside_endpoints"):
            return "stack_network_shared"
    return None


def _owning_workspace_present(env: HostEnv, volume: str) -> bool:
    """Whether a checkout the volume's (possibly truncated) workspace names is on disk.

    An unreadable ``deploy-src`` stops the run: ownership is unknown.
    """
    match = tier_policy.WORKSPACE_VOLUME_PATTERN.fullmatch(volume)
    if match is None:
        return True
    workspace = match.group("workspace")
    try:
        names = os.listdir(env.sandbox_home / "deploy-src")
    except FileNotFoundError:
        return False
    except OSError:
        raise EvidenceLost("workspace_ownership") from None
    return bool(tier_policy._workspace_matches(workspace, names))


def probe_revalidator(env: HostEnv, *, deadline: float,
                      extra: Callable[[Mapping[str, Any]], str | None] | None = None,
                      policy: kp.HostCleanupPolicy | None = None,
                      approved: frozenset | None = None,
                      volume_evidence: Mapping[str, str | None] | None = None):
    """Fresh safety evidence, pins, process paths, git state and stack per candidate.

    Nothing is reused from one candidate to the next. A workspace's stack is
    listed again (every container, volume and network its teardown would
    remove); a pinned, co-tenant or shared member keeps the workspace, and
    with ``approved`` every member must have been approved. The exact
    members checked are kept in ``revalidate.scopes[locator]`` for the
    teardown to enforce. A standalone package volume must still have no
    workspace on disk, be idle (creation time and data mtime) and match the
    planned ``volume_evidence`` (creation time, labels, mountpoint);
    without that evidence it is ``changed``. What was checked is kept in
    ``revalidate.volumes[locator]`` for the probe to check again under its
    reclaim guard.
    """
    planned_volumes = dict(volume_evidence or {})
    safety = _safety_check(env)

    def revalidate(item: Mapping[str, Any]) -> str | None:
        reason = _decide(item)
        if reason:
            revalidate.skipped.append((dict(item), reason))
        return reason

    revalidate.skipped = []
    revalidate.scopes = {}
    revalidate.volumes = {}

    def _decide(item: Mapping[str, Any]) -> str | None:
        if env.monotonic() >= deadline:
            return "revalidation_budget_exhausted"
        lost = safety()
        if lost:
            raise EvidenceLost(lost)
        pins = _fresh_pins(env)
        busy = _fresh_busy(env, deadline)
        if extra is not None:
            reason = extra(item)
            if reason:
                return reason
        locator = str(item.get("locator") or "")
        name = str(item.get("display_name") or Path(locator).name)
        if name in pins or locator in pins:
            return "pinned"
        if item.get("kind") in {"worktree", "runtime"}:
            if locator in busy or os.path.realpath(locator) in busy:
                return "in_use"
        if item.get("kind") == "volume":
            # Fresh ownership, labels, co-tenants, pins, attachment, idleness
            # and the planned evidence; a workspace on disk owns it instead.
            try:
                state = ev.volume_state(env.run, locator)
            except (OSError, ValueError):
                raise EvidenceLost("container_engine") from None
            if state is None:
                return "already_absent"
            if policy is None:
                return "unknown_ownership"
            reason = kp.package_volume_keep(locator, state.get("labels"), state.get("users") or (),
                                            policy, pins)
            if reason:
                return reason
            if _owning_workspace_present(env, locator):
                return "owned_by_present_workspace"
            reason = kp.package_volume_idle_keep(state.get("created_at"), state.get("data_mtime"),
                                                 env.wall(), policy.idle_window_seconds)
            if reason:
                return reason
            planned = planned_volumes.get(locator)
            if planned is None or kp.package_volume_evidence(state) != planned:
                return "changed"
            revalidate.volumes[locator] = {
                "created_at": state.get("created_at_raw"),
                "labels": dict(state.get("labels") or {}),
                "mountpoint": str(state.get("mountpoint") or ""),
                "data_mtime": state.get("data_mtime"),
                "require_owner_absent": True,
            }
        if item.get("kind") == "worktree":
            if Path(locator).exists():
                git, _detail = ev.git_state(locator, env.run)
                # Same opt-in as planning, re-read now: a new commit, stash,
                # unreadable state or recent touch keeps the checkout.
                if git != "clean" and not (
                        git == "uncommitted"
                        and dirty_deploy_src_reapable(env, policy, locator)):
                    return git
            stack = ev.workspace_stack(env.run, Path(locator).name)
            bound = ev.container_details(env.run, _bound_ids(item)) if stack is not None else None
            if stack is None or bound is None:
                raise EvidenceLost("container_engine")
            protected = stack_protection(stack, policy, pins, bound)
            if protected:
                return protected
            identities = stack_identities(stack, item)
            if approved is not None and any(
                    value not in approved for values in identities.values() for value in values):
                return "incompletely_approved"
            revalidate.scopes[locator] = {
                # The planned strays too: the teardown removes no container
                # this set does not name.
                "containers": list(dict.fromkeys(
                    [str(row["id"]) for row in stack.get("containers") or ()] + _stray_ids(item))),
                "volumes": [str(row["name"]) for row in stack.get("volumes") or ()],
                "networks": [str(row["id"]) for row in stack.get("networks") or ()],
            }
        return None

    return revalidate


# --------------------------------------------------------------------------
# reporting
# --------------------------------------------------------------------------

def _sum_entries(block: Mapping[str, Any]) -> tuple[int, int]:
    total = unmeasured = 0
    for entry in block.get("entries") or ():
        size = (entry or {}).get("size_bytes")
        if isinstance(size, int) and not isinstance(size, bool):
            total += size
        else:
            unmeasured += 1
    return total, unmeasured


def engine_totals(env: HostEnv, *, timeout: float = ev.DOCKER_DF_TIMEOUT) -> dict:
    code, out, _err = env.run(["docker", "system", "df", "--format", "{{json .}}"], timeout)
    totals: dict[str, int | None] = {}
    if code != 0:
        return totals
    for row in ev._json_lines(out):
        if not isinstance(row, Mapping):
            continue
        kind = str(row.get("Type") or "").lower()
        key = ("images" if kind.startswith("image") else "containers" if kind.startswith("container")
               else "volumes" if "volume" in kind else "build_cache" if "cache" in kind else None)
        if key:
            totals[key] = ev._size(row.get("Size"))
    return totals


def attribution(env: HostEnv, result: KeepSetRun, *, capacity_before, capacity_after,
                removal_bytes: int, budget_seconds: float) -> dict:
    """FR-011: reconcile used space; shared image layers once (engine total)."""
    deadline = env.monotonic() + budget_seconds
    totals = (engine_totals(env, timeout=max(min(ev.DOCKER_DF_TIMEOUT, budget_seconds), 1.0))
              if result.docker.get("complete") else {})
    unreadable: dict[str, str] = {}
    if not totals:
        unreadable["docker"] = "container engine totals unavailable"
    sizes = ev.attribution_sizes(
        env.run, sandbox_home=env.sandbox_home, user_home=env.user_home,
        cotenant_paths=[path for c in result.policy.cotenants for path in c.paths],
        privileged=env.privileged, homes_root=env.homes_root,
        budget_seconds=max(deadline - env.monotonic(), 0.0), measure_deploy=True,
    )
    unreadable.update(sizes.get("unreadable") or {})
    items = result.host_plan.items if result.host_plan else ()
    unknown_volume = sum(item.bytes or 0 for item in items if item.owner == "unknown" and item.kind == "volume")
    unknown_image = sum(item.bytes or 0 for item in items if item.owner == "unknown" and item.kind == "image")
    images, volumes, cache = totals.get("images"), totals.get("volumes"), totals.get("build_cache")
    unknown_volume = min(unknown_volume, volumes) if isinstance(volumes, int) else unknown_volume
    unknown_image = min(unknown_image, images) if isinstance(images, int) else unknown_image
    deploy, deploy_unmeasured = _sum_entries(result.block)
    deploy_basis = "entry_sum_hardlinks_counted_per_entry"
    if isinstance(sizes.get("deployment_sources"), int):
        deploy, deploy_basis = sizes["deployment_sources"], "du_hardlinks_once"
        unreadable.pop("deployment_sources", None)
    tmp_bytes = sum(int(item.get("size_bytes") or 0) for item in result.tmp.get("items") or ())
    internals = None
    roots = (sizes.get("docker_root"), sizes.get("containerd_root"), sizes.get("container_logs"))
    if all(isinstance(value, int) for value in roots) and all(
            isinstance(value, int) for value in (images, volumes, cache)):
        # Docker 29's containerd store keeps images and cache in
        # /var/lib/containerd and volumes and logs in /var/lib/docker; what
        # the engine does not account for in either root is internals.
        internals = max(roots[0] + roots[1] - images - volumes - cache - roots[2], 0)
    elif "docker_internals" not in unreadable:
        unreadable["docker_internals"] = unreadable.get("docker_root") or "not readable without privilege"
    categories = {
        "deployment_sources": deploy,
        "docker_images": None if images is None else max(images - unknown_image, 0),
        "docker_volumes": None if volumes is None else max(volumes - unknown_volume, 0),
        "build_cache": cache,
        "container_logs": sizes.get("container_logs"),
        "docker_internals": internals,
        "tmp": tmp_bytes if result.tmp.get("complete") else None,
        "runtime": sizes.get("runtime"),
        "sandbox_other": sizes.get("sandbox_other"),
        "home_leftovers": sizes.get("home_leftovers"),
        "cotenant_other_owner": sizes.get("cotenant_other_owner"),
    }
    used = (capacity_after or {}).get("used_bytes") if isinstance(capacity_after, Mapping) else None
    report = kp.reconcile_attribution(
        used_bytes=used if isinstance(used, int) else None, categories=categories,
        unknown_bytes=unknown_volume + unknown_image, unreadable=unreadable,
        capacity_before=capacity_before, capacity_after=capacity_after,
        removal_attributed_bytes=removal_bytes,
    )
    report["deployment_sources_unmeasured"] = deploy_unmeasured
    report["deployment_sources_basis"] = deploy_basis
    report["docker_images_basis"] = "engine_total_shared_layers_once"
    report["privileged"] = bool(sizes.get("privileged"))
    for key in ("home_leftovers_top", "cotenant_other_owner_top"):
        if sizes.get(key):
            report[key] = sizes[key]
    return report


def summary(result: KeepSetRun) -> dict:
    """Compact, bounded description of the plan for a run record or preview."""
    data = result.probe_data
    # Volumes outside the workspace-package pattern are decided by the
    # host-local selection; only report what the probe pass itself kept.
    skipped = [row for row in data.get("skipped") or () if isinstance(row, Mapping)
               and not (row.get("kind") == "volume"
                        and row.get("reason") == "volume_not_workspace_scoped")]
    items = result.host_plan.items if result.host_plan else ()
    containers = result.docker.get("containers") or ()
    return {
        "policy": result.policy.to_dict(),
        "evidence": {"complete": result.complete, "missing": list(result.missing)},
        "checkouts": {
            "candidates": len(result.probe_candidates),
            "candidate_bytes": sum(int(item.get("bytes") or 0) for item in result.probe_candidates),
            "unmeasured_candidates": sum(1 for item in result.probe_candidates
                                         if item.get("size_state") == "unmeasured"),
            "kept_by_reason": _kept_counts(skipped),
        },
        "host_items": {
            "candidates": sum(1 for item in items if item.decision == "remove" and item.kind != "build_cache"),
            "candidate_bytes": sum(item.bytes or 0 for item in items
                                   if item.decision == "remove" and item.kind != "build_cache"),
            "kept_by_reason": kp.kept_by_reason(item for item in items if item.kind != "build_cache"),
        },
        "unknown": kp.unknown_report(items),
        "build_cache": result.host_plan.cache.to_dict() if result.host_plan else None,
        "reported": {
            "stopped_containers": sum(1 for item in containers if not item.get("running")),
            "running_containers": sum(1 for item in containers if item.get("running")),
        },
    }


def legacy_globs(result: KeepSetRun, globs: Iterable[str], run_index: int) -> dict | None:
    # What each former glob would have kept out of this run's removals.
    return kp.legacy_glob_report(list(globs), result.probe_candidates, run_index=run_index)


# --------------------------------------------------------------------------
# execution
# --------------------------------------------------------------------------

def execute(service, result: KeepSetRun, env: HostEnv, *, run_id: str, trigger: str,
            deadline: float, host_filter: Callable[[kp.KeepSetItem], str | None] | None = None,
            probe_extra: Callable[[Mapping[str, Any]], str | None] | None = None,
            runtime: Path | None = None, approved: frozenset | None = None) -> dict:
    """Apply the plan: probe executor first, then host-local kinds."""
    from ..host_guard import try_reclaim_guard

    out: dict[str, Any] = {"probe": None, "host": None, "stopped": None}
    data = result.probe_data
    manifest = env.runtime / "resources" / "deletions" / f"{run_id}.jsonl"
    if result.probe_candidates:
        revalidate = probe_revalidator(env, deadline=deadline, extra=probe_extra,
                                       policy=result.policy, approved=approved,
                                       volume_evidence=package_volume_evidence(result.docker))

        def scope(item: Mapping[str, Any]) -> dict:
            if item.get("kind") == "volume":
                # Always sent: the probe re-inspects the volume under its
                # guard, and evidence the revalidator did not record (None)
                # refuses the removal.
                return {"expected_volume": revalidate.volumes.get(str(item.get("locator") or ""))}
            if item.get("kind") != "worktree":
                return {}
            # Always sent for a workspace: the teardown removes nothing else,
            # and a scope the revalidator did not record (None) refuses it.
            return {"teardown_scope": revalidate.scopes.get(str(item.get("locator") or "")),
                    "require_teardown_scope": True}

        payload = service.cleanup(
            plan_id=data["plan_id"], confirm=True, trigger=trigger,
            budget_seconds=max(deadline - env.monotonic(), 1.0), run_id=run_id,
            revalidate=revalidate, execution_purpose=EXECUTION_PURPOSE,
            candidate_extra=scope,
        )
        out["probe"] = payload
        # Items revalidation kept never reached the probe; record them in the
        # same manifest so every planned item has an outcome (FR-018).
        for item, reason in revalidate.skipped:
            try:
                manifest_append(manifest, {
                    "schema": 1, "run_id": run_id, "seq": item.get("seq"), "phase": "outcome",
                    "path": item.get("locator"), "kind": item.get("kind"),
                    "identity": f"{item.get('kind')}:{item.get('locator')}",
                    "status": "skipped", "reason": str(reason)[:64], "bytes": None,
                    "verified_absent": False, "trigger": trigger,
                })
            except OSError:
                break
        lost = (payload.get("data") or {}).get("evidence_lost")
        if lost:
            out["stopped"] = lost
            return out
        if payload.get("status") == "refused":
            out["stopped"] = str((payload.get("error") or {}).get("code") or "plan_refused")[:64]
            return out
        if payload.get("status") == "skipped":
            # A live job briefly held the checkout reclaim guard; skip the
            # remaining checkout submissions but continue to independent
            # host-local items (volumes, images, build cache, /tmp, orphans),
            # each of which revalidates its own fresh evidence and locks.
            out["probe_busy"] = True
        else:
            data_out = payload.get("data")
            if not isinstance(data_out, Mapping) or not isinstance(data_out.get("outcomes"), list):
                # No account of what the probe did: never go on to host-local
                # removals, and never report the run as a success.
                out["stopped"] = "probe_indeterminate"
                return out
            if data_out.get("budget_exhausted"):
                # The run bound is spent; the record reports it as timed out.
                return out
            if payload.get("ok") is not True or payload.get("status") not in {"completed", "partial"}:
                out["stopped"] = "probe_indeterminate"
                return out
    host_items = [item for item in (result.host_plan.items if result.host_plan else ())
                  if item.decision == "remove"]
    if host_filter is not None:
        host_items = [item for item in host_items if host_filter(item) != "not_approved"]
    if not host_items:
        if out.get("probe_busy") and not out.get("stopped"):
            out["stopped"] = "host_reclaim_busy"
        return out
    def image_refs() -> tuple[frozenset, bool]:
        return ev.hosted_image_refs(env.sandbox_home)

    fresh = Revalidator(
        policy=result.policy, run=env.run, now=env.wall,
        pins=lambda: _fresh_pins(env),
        busy_paths=lambda: _fresh_busy(env, deadline),
        safety=_safety_check(env), uid=env.uid, tmp_root=env.tmp_root,
        sandbox_home=env.sandbox_home, image_refs=image_refs,
        local_safety=_safety_check(env, engine=False), busy_ttl=BUSY_SNAPSHOT_SECONDS,
    )

    def revalidator(item: kp.KeepSetItem) -> str | None:
        return (host_filter(item) if host_filter is not None else None) or fresh(item)

    guard_runtime = runtime or env.runtime

    def item_guard(item: kp.KeepSetItem):
        # Only deploy-src items take the reclaim guard, one item at a time.
        # Holding it for the whole pass locked every checkout publication
        # (``sb job-start --remote``) out for as long as the pass ran.
        if item.kind not in DEPLOY_SRC_KINDS:
            return None
        return try_reclaim_guard(runtime=guard_runtime, holder="keepset_reclaim")

    out["host"] = apply_items(host_items, run_id=run_id, manifest=manifest,
                              revalidate=revalidator, run=env.run, policy=result.policy,
                              deadline=deadline, trigger=trigger, sandbox_home=env.sandbox_home,
                              item_guard=item_guard)
    out["stopped"] = out["host"].get("stopped")
    return out


def _fresh_pins(env: HostEnv) -> Mapping[str, Any]:
    pins, ok = ev.read_pins(env.store_root)
    if not ok:
        raise EvidenceLost("pins")
    return pins


def applied_counts(applied: Mapping[str, Any]) -> dict:
    """Removed / skipped / bytes from both executors, for the run record."""
    removed = 0
    reclaimed = 0
    skipped: dict[str, int] = {}
    unmeasured_removed = 0
    probe = applied.get("probe") or {}
    for item in (probe.get("data") or {}).get("outcomes") or ():
        if not isinstance(item, Mapping):
            continue
        if item.get("status") == "removed":
            removed += 1
        elif item.get("status") == "skipped":
            reason = str(item.get("reason") or "skipped")[:64]
            skipped[reason] = skipped.get(reason, 0) + 1
    reclaimed += int((probe.get("data") or {}).get("observed_reclaimed_bytes") or 0)
    for item in (applied.get("host") or {}).get("outcomes") or ():
        if item.get("status") == "removed":
            removed += 1
            reclaimed += int(item.get("bytes") or 0)
            if item.get("size_state") == "unmeasured":
                unmeasured_removed += 1
        elif item.get("status") == "skipped":
            reason = str(item.get("reason") or "skipped")[:64]
            skipped[reason] = skipped.get(reason, 0) + 1
    return {"removed": removed, "bytes": reclaimed, "skipped": skipped,
            "unmeasured_removed": unmeasured_removed}


# --------------------------------------------------------------------------
# preview and one-time approved apply
# --------------------------------------------------------------------------

def preview_items(result: KeepSetRun, env: HostEnv | None = None,
                  kept: list | None = None) -> list[dict]:
    """Removable identities; a workspace lists every member its teardown would remove.

    With ``env``, each workspace's stack (every Compose container, volume and
    network of its projects, plus containers bound to the checkout) is listed
    as separate identities. A stack that cannot be read or has a pinned,
    co-tenant or shared member is not offered; it goes to ``kept``.
    """
    rows: list[dict] = []
    for item in result.probe_candidates:
        identity = f"{item.get('kind')}:{item.get('locator')}"
        stack = {"containers": [], "volumes": [], "networks": []}
        if env is not None and item.get("kind") == "worktree":
            listed = ev.workspace_stack(env.run, Path(str(item.get("locator") or "")).name)
            bound = ev.container_details(env.run, _bound_ids(item)) if listed is not None else None
            protected = "stack_unreadable" if listed is None or bound is None else stack_protection(
                listed, result.policy, result.pins, bound)
            if protected:
                if kept is not None:
                    kept.append({"identity": identity, "reason": protected})
                continue
            stack = listed
        members = stack_identities(stack, item)
        rows.append({
            "identity": identity,
            "kind": item.get("kind"), "locator": item.get("locator"),
            "display_name": item.get("display_name"), "reason": item.get("reason"),
            "bytes": item.get("bytes"), "size_state": item.get("size_state", "measured"),
            "digest": _approval_digest(item, result.docker),
            "containers": members["containers"],
            "stack": [value for values in members.values() for value in values],
        })
        for kind, values in (("container", members["containers"]),
                             ("stack_volume", members["volumes"]),
                             ("network", members["networks"])):
            for value in values:
                rows.append({"identity": value, "kind": kind, "workspace": identity,
                             "reason": "workspace_stack"})
    for item in (result.host_plan.items if result.host_plan else ()):
        if item.decision == "remove":
            rows.append({**item.to_dict()})
    return rows


def _preview_dir(env: HostEnv) -> Path:
    path = env.store_root / PREVIEW_DIR
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise OSError("preview directory is unsafe")
    return path


def write_preview(env: HostEnv, plan_id: str, payload: Mapping[str, Any]) -> Path:
    if not _PLAN_ID.fullmatch(plan_id):
        raise ValueError("invalid plan id")
    path = _preview_dir(env) / f"{plan_id}.json"
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(4)}")
    descriptor = os.open(str(temporary), os.O_CREAT | os.O_WRONLY | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        os.write(descriptor, (json.dumps(dict(payload), sort_keys=True) + "\n").encode())
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    os.replace(temporary, path)
    return path


def read_preview(env: HostEnv, plan_id: str) -> dict | None:
    if not _PLAN_ID.fullmatch(str(plan_id or "")):
        return None
    path = env.store_root / PREVIEW_DIR / f"{plan_id}.json"
    try:
        descriptor = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return None
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            return None
        with os.fdopen(descriptor, "rb") as handle:
            descriptor = -1
            raw = handle.read(_MAX_PREVIEW_BYTES + 1)
    finally:
        if descriptor >= 0:
            os.close(descriptor)
    if len(raw) > _MAX_PREVIEW_BYTES:
        return None
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def read_selection(path: str | Path) -> list[str]:
    """Approved identities: a JSON list, ``{"identities": [...]}`` or one per line."""
    text = Path(path).read_text(encoding="utf-8")
    try:
        value = json.loads(text)
    except ValueError:
        value = [line.strip() for line in text.splitlines()
                 if line.strip() and not line.lstrip().startswith("#")]
    if isinstance(value, dict):
        value = value.get("identities")
    if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
        raise ValueError("selection must list item identities")
    return list(dict.fromkeys(value))


class OperationRefused(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def preview_policy(host_config: Mapping[str, Any] | None) -> tuple[kp.HostCleanupPolicy, str]:
    """The policy a preview or one-time apply evaluates.

    An absent ``resources.cleanup_policy`` is refused (deny by default); a
    policy still in ``legacy`` mode is evaluated as ``keep_set`` so the owner
    can preview before switching the timer over.
    """
    resources = (host_config or {}).get("resources") if isinstance(host_config, Mapping) else None
    if not isinstance(resources, Mapping) or resources.get("cleanup_policy") is None:
        raise OperationRefused(
            "cleanup_policy_absent",
            "set resources.cleanup_policy in this host's sandbox.local.yml before a keep-set preview")
    policy = kp.parse_policy(host_config)
    if not policy.valid:
        raise OperationRefused("cleanup_policy_invalid", "; ".join(policy.errors))
    mode = policy.mode
    if mode != "keep_set":
        from dataclasses import replace as _replace
        policy = _replace(policy, mode="keep_set")
    return policy, mode


def preview(service, env: HostEnv, *, host_config: Mapping[str, Any] | None,
            budget_seconds: float = 900.0, item_limit: int = 50) -> dict:
    """Plan and attribute like the routine; write the preview file; remove nothing."""
    policy, configured_mode = preview_policy(host_config)
    begin = env.monotonic()
    # The probe plan is never saved: the one-time apply plans again, and no
    # plan made here can be executed by any cleanup path.
    result = plan_keepset(service, policy, env, budget_seconds=budget_seconds * 0.7, persist=False)
    now = env.wall()
    block = summary(result)
    if result.missing:
        # Missing safety evidence: report it, offer nothing to approve and
        # write no preview file, so no apply can be bound to this plan.
        return {
            "plan_id": None, "preview_path": None, "configured_mode": configured_mode,
            "previewed_as": "keep_set", "expires_at": None,
            "missing": list(result.missing), "summary": block,
            "item_count": 0, "items": [], "items_truncated": False,
        }
    plan_id = secrets.token_hex(16)
    kept: list[dict] = []
    items = preview_items(result, env, kept)
    if kept:
        block["workspaces_kept"] = kept[:100]
    capacity_now = env.capacity()
    block["attribution"] = attribution(
        env, result, capacity_before=capacity_now, capacity_after=capacity_now, removal_bytes=0,
        budget_seconds=max(budget_seconds - (env.monotonic() - begin), 1.0))
    payload = {
        "schema": 1, "plan_id": plan_id, "created_at": now,
        "expires_at": now + PREVIEW_TTL_SECONDS, "configured_mode": configured_mode,
        "summary": block, "items": items,
    }
    path = write_preview(env, plan_id, payload)
    return {
        "plan_id": plan_id, "preview_path": str(path), "configured_mode": configured_mode,
        "previewed_as": "keep_set", "expires_at": payload["expires_at"],
        "summary": block, "item_count": len(items), "items": items[:max(item_limit, 0)],
        "items_truncated": len(items) > item_limit,
    }


def apply_approved(service, env: HostEnv, *, host_config: Mapping[str, Any] | None,
                   plan_id: str, approved: Iterable[str], budget_seconds: float = 1800.0) -> dict:
    """FR-016: remove only approved identities; no other pass; every rule re-applied."""
    stored = read_preview(env, plan_id)
    if stored is None:
        raise OperationRefused("preview_unknown", f"no preview {plan_id!r} on this host")
    if not isinstance(stored.get("expires_at"), (int, float)) or stored["expires_at"] <= env.wall():
        raise OperationRefused("preview_expired", "the preview has expired; preview again")
    policy, _mode = preview_policy(host_config)
    approved_set = set(approved)
    rows = {str(row.get("identity")): row for row in stored.get("items") or ()
            if isinstance(row, Mapping) and row.get("identity")}
    not_in_preview = sorted(approved_set - set(rows))
    approved_set &= set(rows)
    locators = [str(rows[key].get("locator")) for key in approved_set
                if rows[key].get("kind") in {"worktree", "volume", "runtime"}
                and key.startswith(("worktree:", "volume:", "runtime:"))
                and rows[key].get("digest") is not None and "containers" in rows[key]]
    begin = env.monotonic()
    deadline = begin + budget_seconds
    result = plan_keepset(service, policy, env, budget_seconds=min(budget_seconds * 0.5, 900.0),
                          only_locators=locators)
    if result.missing:
        raise OperationRefused("safety_evidence_missing",
                               "safety evidence missing: " + ", ".join(result.missing))

    def probe_extra(item: Mapping[str, Any]) -> str | None:
        identity = f"{item.get('kind')}:{item.get('locator')}"
        row = rows.get(identity)
        if row is None or identity not in approved_set:
            return "not_approved"
        if _approval_digest(item, result.docker) != row.get("digest"):
            return "changed"
        # Every stack member the preview listed must be approved too; the
        # revalidator also requires it of every member listed now.
        if item.get("kind") == "worktree" and any(
                member not in approved_set
                for member in list(row.get("stack") or ()) + _container_identities(item)):
            return "incompletely_approved"
        return None

    def host_filter(item: kp.KeepSetItem) -> str | None:
        if item.identity not in approved_set:
            return "not_approved"
        if rows[item.identity].get("digest") != item.digest:
            return "changed"
        return None

    run_id = secrets.token_hex(16)
    applied = execute(service, result, env, run_id=run_id, trigger="one_time_approved",
                      deadline=deadline, host_filter=host_filter, probe_extra=probe_extra,
                      approved=frozenset(approved_set))
    counts = applied_counts(applied)
    host_planned = {item.identity for item in (result.host_plan.items if result.host_plan else ())
                    if item.decision == "remove"}
    probe_planned = {f"{item.get('kind')}:{item.get('locator')}" for item in result.probe_candidates}
    no_longer_eligible = sorted(
        key for key in approved_set
        if not key.startswith(("container:", "stack_volume:", "network:"))
        and key not in host_planned and key not in probe_planned)
    report = {
        "plan_id": plan_id, "run_id": run_id,
        "manifest": f"deletions/{run_id}.jsonl",
        "approved": len(approved_set), "not_in_preview": not_in_preview[:100],
        "no_longer_eligible": no_longer_eligible[:100],
        "removed": counts["removed"], "bytes_reclaimed": counts["bytes"],
        "skipped_reasons": counts["skipped"], "stopped": applied.get("stopped"),
    }
    try:
        path = _preview_dir(env) / f"{plan_id}.applied-{run_id}.json"
        path.write_text(json.dumps(report, sort_keys=True) + "\n")
        os.chmod(path, 0o600)
    except OSError:
        pass
    return report


__all__ = [
    "OperationRefused", "apply_approved", "preview", "preview_policy",
    "HostEnv", "KeepSetRun", "applied_counts", "attribution", "execute", "legacy_globs",
    "plan_keepset", "preview_items", "probe_revalidator", "read_preview", "read_selection",
    "stack_identities", "stack_protection", "summary", "write_preview",
]
