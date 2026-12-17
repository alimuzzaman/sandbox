"""The timer's entry point: one bounded safe-tier reclamation pass.

Sequence: load the recorded routine, finalize any record the init-system
backstop left open, pre-check the host guard and apply locks, open a run
record, plan the safe tier with the workspace-reap selection, refuse on an
incomplete inventory, execute the reviewed plan with the
``scheduled_routine`` trigger, and close the record.

The run enforces its own bound: planning and removal budgets come from what
is left of the recorded timeout, and the probe stops removing at its deadline.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import ExitStack, contextmanager, nullcontext
from datetime import timedelta
import os
import re
import secrets
import sqlite3
import stat
import time
from pathlib import Path
from typing import Any

from ..host_guard import apply_transaction_active, host_runtime, try_reclaim_guard
from ..models import utc_now
from .contract import span_seconds
from .store import RoutineStore, manifest_reference, utc_iso

TRIGGER = "scheduled_routine"
# Leave the probe room to report and the record room to be written before the
# init-system backstop (bound + 60s) fires. Planning a host with ~1,000
# workspaces needs a full du of deploy-src (138 s on xspeed-dev), so the plan
# may use most of the run; the rest is for removal.
_PLAN_BUDGET_CAP = 900.0
_PLAN_SHARE = 0.6
_MIN_REMOVAL_BUDGET = 5.0
_RENEWAL_MIN_BUDGET = 1200.0

# Job retention after each run: the `sb job-retention` default age, at most
# this many jobs and seconds per run, so a large backlog drains over several
# nights. Legacy workspace metadata leaves follow the same age.
JOB_RETENTION_DAYS = 7
JOB_RETENTION_LIMIT = 2000
LEGACY_WORKSPACE_LIMIT = 500
_JOB_RETENTION_BATCH = 200
_JOB_RETENTION_MAX_CALLS = 50
_JOB_RETENTION_BUDGET = 60.0
_LEGACY_BUDGET = 15.0
_LEGACY_SCAN_LIMIT = 20000
# Left for writing the run record before the init-system backstop.
_RETENTION_RESERVE = 30.0
_TERMINAL = ("succeeded", "failed", "timed_out", "cancelled", "interrupted")
_SAFE_NAMESPACE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_SAFE_LABEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_DIR_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)


def _inventory_actionable(data: Mapping) -> bool:
    """Whether a safe plan may be applied although some evidence is partial.

    Every entry must be listed and the container evidence whole: those decide
    what is in use. A size that could not be measured only keeps its own entry
    out of the plan (``size_unmeasured``), so it no longer stops the whole run.
    A plan from an older probe without the two fields keeps the old rule.
    """
    if data.get("truncated"):
        return False
    listed, engine = data.get("deployment_inventory_complete"), data.get("engine_complete")
    if isinstance(listed, bool) and isinstance(engine, bool):
        return listed and engine
    return data.get("inventory_status") == "complete"


def _host_revision() -> str:
    from sandbox.services.runtime_revision import runtime_revision

    return runtime_revision(Path(__file__).resolve().parents[3])


def _host_config() -> Mapping[str, Any]:
    from sandbox.core._config import load_config

    return load_config()


def _default_service():
    from ..context import reclaim_service

    return reclaim_service(None)


def effective_exclusions(routine: Mapping[str, Any], host_config: Mapping[str, Any] | None) -> list[str]:
    """Routine exclusions plus the host's own ``resources.reclaim_exclude``.

    The operator's local configuration never reaches the host, so it cannot
    affect a run (FR-012).
    """
    configured = ((host_config or {}).get("resources") or {}).get("reclaim_exclude") or ()
    if isinstance(configured, str):
        configured = (configured,)
    patterns = [*(routine.get("exclusions") or ()), *configured]
    return list(dict.fromkeys(item for item in patterns if isinstance(item, str) and item))


def _skipped_counts(items) -> dict[str, int]:
    counts: dict[str, int] = {}
    for item in items or ():
        if isinstance(item, Mapping):
            reason = str(item.get("reason") or "skipped")[:64]
            counts[reason] = counts.get(reason, 0) + 1
    return counts


def _merge_counts(*maps: Mapping[str, int]) -> dict[str, int]:
    merged: dict[str, int] = {}
    for counts in maps:
        for key, value in counts.items():
            merged[key] = merged.get(key, 0) + value
    return merged


def run_routine(
    *,
    runtime: Path | None = None,
    store: RoutineStore | None = None,
    service_factory: Callable[[], Any] | None = None,
    host_config: Mapping[str, Any] | None = None,
    revision: str | None = None,
    clock: Callable = utc_now,
    monotonic: Callable[[], float] = time.monotonic,
    keepset_env: Any = None,
    job_service_factory: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    """Run once and return ``{"ok", "run"}`` (or a typed refusal).

    With ``resources.cleanup_policy.mode: keep_set`` in the host config the
    general passes follow spec 090 (:func:`_keepset_pass`); otherwise the run
    is the spec 057 safe-tier pass, unchanged. Either way, a run that was not
    skipped as busy then runs :func:`_job_retention_pass`. A due storage scan
    starts after the removals, so its index does not count what they deleted,
    or first when the previous run timed out.
    """
    runtime = Path(runtime or host_runtime())
    store = store or RoutineStore(runtime / "resources" / "cleanup-routine")
    routine = store.read_config()
    if not routine or routine.get("enabled") is not True:
        return {"ok": False, "run": None, "error": {
            "code": "routine_disabled", "message": "the cleanup routine is not enabled"}}
    bound = float(span_seconds(str(routine.get("timeout") or "30min")))
    store.finalize_stale(now=clock(), default_timeout_seconds=bound)
    # A run stopped from outside never reached its scan: start this one's first.
    scan_first = any(item.get("outcome") == "timed_out" for item in store.runs(limit=1))

    started = monotonic()
    record: dict[str, Any] = {
        "schema": 1,
        "run_id": secrets.token_hex(16),
        "started_at": utc_iso(clock()),
        "ended_at": None,
        "outcome": "running",
        "reason": None,
        "bytes_reclaimed": 0,
        "removed": 0,
        "skipped": 0,
        "skipped_reasons": {},
        "runtime_revision": revision or _host_revision(),
        "manifest": None,
        "timeout_seconds": bound,
    }

    def close(outcome: str, reason: str | None = None) -> dict[str, Any]:
        # Keep the outcome whatever stops the rest of this process.
        record.update({"outcome": outcome, "reason": reason,
                       "ended_at": utc_iso(clock())})
        store.write_run(record)
        if outcome != "skipped_busy" and "job_retention" not in record:
            record["job_retention"] = _job_retention_pass(
                runtime, remaining=bound - (monotonic() - started) - _RETENTION_RESERVE,
                monotonic=monotonic, clock=clock, job_service_factory=job_service_factory)
        if "storage_index" not in record:
            record["storage_index"] = _storage_index_pass(runtime)
        record["ended_at"] = utc_iso(clock())
        store.write_run(record)
        return {"ok": outcome in {"reclaimed", "nothing_to_do"}, "run": record}

    store.write_run(record)
    if scan_first:
        record["storage_index"] = _storage_index_pass(runtime)
        store.write_run(record)

    # A busy host costs no inventory: check before planning.  The probe takes
    # the guard again for the removal itself, which closes the race.
    if apply_transaction_active():
        return close("skipped_busy", "apply_transaction_active")
    with try_reclaim_guard(runtime=runtime, holder="cleanup_routine") as acquired:
        pass
    if not acquired:
        return close("skipped_busy", "host_reclaim_busy")

    host_config = _host_config() if host_config is None else host_config
    from ..keepset.policy import parse_policy

    cleanup_policy = parse_policy(host_config)
    # Spec 077: expired or merged temporary hosted targets go first, under the
    # guard; their removals count in this run, their record stays on the host.
    hosted = _hosted_pass(runtime, record["run_id"], bound - (monotonic() - started),
                          allow_caddy=cleanup_policy.keep_set and cleanup_policy.valid)
    record["hosted_targets"] = hosted
    hosted_removed = sum(1 for item in hosted.get("outcomes") or () if item.get("status") == "reaped")
    # Targets the reaper left alone before trying (``skipped``: front door, recent
    # apply, invalid record) count too, so no expired target is hidden.
    hosted_skipped = _skipped_counts(
        {"reason": "hosted_" + str(item.get("reason") or "skipped")}
        for item in [*(hosted.get("skipped") or ()), *(hosted.get("outcomes") or ())]
        if isinstance(item, Mapping) and item.get("status") in {"failed", "skipped"})
    record["removed"] = hosted_removed
    record["skipped_reasons"] = dict(hosted_skipped)
    record["skipped"] = sum(hosted_skipped.values())
    store.write_run(record)
    # Shared wildcard certificates (cloudflare.dns: wildcard) renew here too, so they
    # never depend on some target being applied in their last 30 days. Only due
    # certificates do any work; one issuance can take most of lego's 900 s budget.
    if bound - (monotonic() - started) > _RENEWAL_MIN_BUDGET:
        record["wildcard_renewal"] = _wildcard_renewal_pass()
        store.write_run(record)
    exclusions = effective_exclusions(routine, host_config)
    if cleanup_policy.keep_set or cleanup_policy.mode == "invalid":
        return _keepset_pass(
            record, close, cleanup_policy, store=store, runtime=runtime,
            service_factory=service_factory, exclusions=exclusions,
            hosted_removed=hosted_removed, hosted_skipped=hosted_skipped,
            remaining=bound - (monotonic() - started), monotonic=monotonic,
            env=keepset_env,
        )
    service = (service_factory or _default_service)()

    remaining = bound - (monotonic() - started)
    try:
        planned = service.plan(
            "safe", budget_seconds=max(min(remaining * _PLAN_SHARE, _PLAN_BUDGET_CAP), 1.0),
            exclude_kinds=("runtime",), exclude_names=tuple(exclusions),
        )
    except Exception:
        return close("refused", "plan_failed")
    if not planned.get("ok"):
        code = str(((planned.get("error") or {}).get("code")) or "plan_failed")[:64]
        return close("refused", code)
    data = planned.get("data") or {}
    plan_skipped = _merge_counts(hosted_skipped, _skipped_counts(data.get("skipped")))
    record["skipped_reasons"] = plan_skipped
    record["skipped"] = sum(plan_skipped.values())
    if not _inventory_actionable(data):
        return close("refused", "inventory_incomplete")
    if not data.get("candidates"):
        return close("reclaimed" if hosted_removed else "nothing_to_do")

    remaining = bound - (monotonic() - started)
    if remaining < _MIN_REMOVAL_BUDGET:
        return close("timed_out", "run_bound_exceeded")
    try:
        payload = service.cleanup(
            plan_id=data["plan_id"], confirm=True, trigger=TRIGGER,
            budget_seconds=remaining, run_id=record["run_id"],
        )
    except Exception:
        record["manifest"] = manifest_reference(record["run_id"])
        return close("refused", "cleanup_failed")
    error = payload.get("error") or {}
    if payload.get("status") == "skipped" and error.get("code") == "host_reclaim_busy":
        detail = (payload.get("data") or {}).get("detail")
        return close("skipped_busy", "apply_transaction_active"
                     if detail == "apply_transaction" else "host_reclaim_busy")

    record["manifest"] = manifest_reference(record["run_id"])
    result = payload.get("data") or {}
    outcomes = [item for item in result.get("outcomes") or () if isinstance(item, Mapping)]
    removed = [item for item in outcomes if item.get("status") == "removed"]
    record["removed"] = hosted_removed + len(removed)
    record["bytes_reclaimed"] = int(result.get("observed_reclaimed_bytes") or 0)
    run_skipped = _skipped_counts(item for item in outcomes if item.get("status") == "skipped")
    record["skipped_reasons"] = _merge_counts(plan_skipped, run_skipped)
    record["skipped"] = sum(record["skipped_reasons"].values())
    if result.get("budget_exhausted"):
        return close("timed_out", "run_bound_exceeded")
    if payload.get("ok") is not True:
        return close("refused", str(error.get("code") or "cleanup_failed")[:64])
    return close("reclaimed", None if payload.get("status") == "completed" else "partial")


def _keepset_pass(record: dict[str, Any], close: Callable, cleanup_policy, *,
                  store: RoutineStore, runtime: Path, service_factory, exclusions,
                  hosted_removed: int, hosted_skipped: Mapping[str, int],
                  remaining: float, monotonic: Callable[[], float], env=None) -> dict[str, Any]:
    """Spec 090: one keep-set for every general pass; deny by default."""
    from ..keepset import routine as keepset

    if not cleanup_policy.valid:
        record["keep_set"] = {"policy": cleanup_policy.to_dict()}
        return close("refused", "cleanup_policy_invalid")
    env = env or keepset.HostEnv.from_host(runtime)
    service = (service_factory or _default_service)()
    begin = monotonic()
    deadline = begin + max(remaining, 0.0)
    capacity_before = env.capacity()
    result = keepset.plan_keepset(
        service, cleanup_policy, env,
        budget_seconds=max(min(remaining * _PLAN_SHARE, _PLAN_BUDGET_CAP), 1.0),
    )
    previous = sum(1 for item in store.runs() if isinstance(item.get("keep_set"), dict))
    block = keepset.summary(result)
    block["run_index"] = previous + 1
    globs = keepset.legacy_globs(result, exclusions, previous + 1)
    if globs is not None:
        block["legacy_globs"] = globs
    record["keep_set"] = block
    kept = {f"kept_{key}"[:64]: value["count"] for key, value in {
        **block["checkouts"]["kept_by_reason"]}.items()}
    record["skipped_reasons"] = _merge_counts(hosted_skipped, kept)
    record["skipped"] = sum(record["skipped_reasons"].values())
    store.write_run(record)

    applied: dict[str, Any] = {}
    if not result.complete:
        outcome, reason = "refused", "safety_evidence_missing"
    elif deadline - monotonic() < _MIN_REMOVAL_BUDGET:
        outcome, reason = "timed_out", "run_bound_exceeded"
    else:
        # Leave the attribution and the record their share of the bound.
        removal_deadline = deadline - min(max((deadline - monotonic()) * 0.15, 30.0), 300.0)
        applied = keepset.execute(
            service, result, env, run_id=record["run_id"], trigger=TRIGGER,
            deadline=max(removal_deadline, monotonic() + _MIN_REMOVAL_BUDGET), runtime=runtime,
        )
        record["manifest"] = manifest_reference(record["run_id"])
        counts = keepset.applied_counts(applied)
        record["removed"] = hosted_removed + counts["removed"]
        record["bytes_reclaimed"] = counts["bytes"]
        record["skipped_reasons"] = _merge_counts(record["skipped_reasons"], counts["skipped"])
        record["skipped"] = sum(record["skipped_reasons"].values())
        block["applied"] = {
            "removed": counts["removed"], "unmeasured_removed": counts["unmeasured_removed"],
            "stopped": applied.get("stopped"),
            "probe_busy": bool(applied.get("probe_busy")),
            "probe_status": (applied.get("probe") or {}).get("status"),
            "host_budget_exhausted": bool((applied.get("host") or {}).get("budget_exhausted")),
        }
        probe = applied.get("probe") or {}
        if applied.get("stopped") == "host_reclaim_busy" and not record["removed"]:
            outcome, reason = "skipped_busy", "host_reclaim_busy"
        elif applied.get("stopped") == "host_reclaim_busy":
            outcome, reason = "reclaimed", "partial"
        elif applied.get("stopped"):
            outcome = "reclaimed" if record["removed"] else "refused"
            reason = "partial" if record["removed"] else "safety_evidence_lost"
        elif (probe.get("data") or {}).get("budget_exhausted") or block["applied"]["host_budget_exhausted"]:
            outcome, reason = "timed_out", "run_bound_exceeded"
        elif record["removed"]:
            outcome = "reclaimed"
            reason = (
                "partial"
                if applied.get("probe_busy") or probe.get("status") not in (None, "completed")
                else None
            )
        elif applied.get("probe_busy"):
            outcome, reason = "skipped_busy", "host_reclaim_busy"
        else:
            outcome, reason = "nothing_to_do", None
    closed = close(outcome, reason)
    # Sizes are only reported, and their walks are the slowest part of a run on
    # a large host: measure last, in the time left, after the run is recorded.
    left = deadline - monotonic() - 10.0
    try:
        block["attribution"] = keepset.attribution(
            env, result, capacity_before=capacity_before, capacity_after=env.capacity(),
            removal_bytes=int(record.get("bytes_reclaimed") or 0), budget_seconds=left,
        ) if left >= 1 else {"error": "run_bound_exceeded"}
    except Exception as exc:  # reporting must never fail the run
        block["attribution"] = {"error": type(exc).__name__}
    store.write_run(record)
    return closed


@contextmanager
def _host_job_service(runtime: Path):
    """This host's durable job service, or None for any other runtime root.

    Only the host's own registry is swept, so a run against a temporary root
    (tests, tools) never touches host job state.
    """
    from sandbox.core._paths import RUNTIME_DIR

    if Path(runtime).resolve() != Path(RUNTIME_DIR).resolve():
        yield None
        return
    from sandbox.application.context import durable_job_dependencies

    dependencies = durable_job_dependencies(exec_startup_sweep=False)
    try:
        yield dependencies["job_service"]
    finally:
        for name in ("job_service", "workspace_service"):
            closer = getattr(getattr(dependencies.get(name), "repository", None), "close", None)
            if callable(closer):
                try:
                    closer()
                except Exception:
                    pass


def _sweep_jobs(service, *, deadline: float, monotonic: Callable[[], float]) -> dict[str, Any]:
    """Bounded ``retention_sweep`` calls; the sweep's own bookmark carries on."""
    cleaned = failed = calls = 0
    truncated = True
    while (cleaned + failed < JOB_RETENTION_LIMIT and calls < _JOB_RETENTION_MAX_CALLS
           and monotonic() < deadline):
        calls += 1
        result = service.retention_sweep(
            retention_days=JOB_RETENTION_DAYS,
            limit=min(_JOB_RETENTION_BATCH, JOB_RETENTION_LIMIT - cleaned - failed))
        for item in result.get("cleaned") or ():
            if isinstance(item, Mapping) and item.get("ok") is False:
                failed += 1
            else:
                cleaned += 1
        if not result.get("truncated"):
            truncated = False
            break
    return {"cleaned_jobs": cleaned, "failed_jobs": failed, "sweeps": calls,
            "jobs_truncated": truncated}


def _legacy_protection(runtime: Path, cutoff_iso: str):
    """Labels, (namespace, label) pairs and paths that keep a legacy leaf.

    Returns None when the job registry or an existing workspace index cannot
    be read: without that evidence nothing is removed.
    """
    registry = runtime / "jobs" / "registry.sqlite3"
    if not registry.is_file():
        return None
    marks = ",".join("?" * len(_TERMINAL))
    try:
        connection = sqlite3.connect(f"{registry.resolve().as_uri()}?mode=ro", uri=True, timeout=1)
        try:
            labels = {row[0] for row in connection.execute(
                f"SELECT DISTINCT workspace_label FROM jobs WHERE lifecycle NOT IN ({marks}) "
                "OR finished_at IS NULL OR finished_at = '' OR finished_at > ? "
                "OR cleanup_state IS NULL OR cleanup_state != 'completed'",
                (*_TERMINAL, cutoff_iso))}
            labels |= {row[0] for row in connection.execute(
                "SELECT DISTINCT workspace_label FROM workspace_leases")}
        finally:
            connection.close()
    except sqlite3.Error:
        return None
    pairs: set[tuple[str, str]] = set()
    paths: set[str] = set()
    index = runtime / "workspaces" / "index.sqlite3"
    if index.exists():
        try:
            connection = sqlite3.connect(f"{index.resolve().as_uri()}?mode=ro", uri=True, timeout=1)
            try:
                rows = connection.execute("SELECT namespace, label, path FROM workspaces").fetchall()
            finally:
                connection.close()
        except sqlite3.Error:
            return None
        for namespace, label, path in rows:
            if isinstance(namespace, str) and isinstance(label, str):
                pairs.add((namespace.replace(":", "-"), label))
            if isinstance(path, str) and path:
                path = os.path.normpath(path)
                paths.add(os.path.dirname(path) if path.endswith("/workspace.json") else path)
    return frozenset(item for item in labels if isinstance(item, str)), pairs, paths


def _old_owned(info: os.stat_result, cutoff: float) -> bool:
    return info.st_uid == os.geteuid() and info.st_mtime < cutoff


def _prune_legacy_workspaces(runtime: Path, *, cutoff: float, cutoff_iso: str,
                             deadline: float, monotonic: Callable[[], float]) -> dict[str, Any]:
    """Remove stale, unreferenced ``runtime/jobs/workspaces/<ns>/<label>`` leaves.

    A leaf goes only when it holds nothing but its ``workspace.json`` (or is
    empty), both are older than the cutoff, no workspace index row names it,
    and no job that is active, recent, leased or awaiting cleanup uses its
    label. Every step opens directories by descriptor without following links.
    A namespace emptied by the pass (or already empty and old) goes too.
    """
    summary: dict[str, Any] = {"status": "complete", "removed": 0, "removed_namespaces": 0,
                               "kept": {}, "truncated": False}
    root = runtime / "jobs" / "workspaces"
    try:
        if not stat.S_ISDIR(root.lstat().st_mode):
            summary["status"] = "unsafe_root"
            return summary
    except FileNotFoundError:
        return summary
    protection = _legacy_protection(runtime, cutoff_iso)
    if protection is None:
        summary["status"] = "evidence_unavailable"
        return summary
    labels, pairs, paths = protection
    indexed_namespaces = {item[0] for item in pairs}
    kept: dict[str, int] = summary["kept"]
    root_path = os.path.normpath(str(root.resolve()))

    def keep(reason: str) -> None:
        kept[reason] = kept.get(reason, 0) + 1

    def removed_total() -> int:
        return summary["removed"] + summary["removed_namespaces"]

    from sandbox.workspaces.maintenance import BaseMaintenanceBusy, base_maintenance_lock

    def exhausted(scanned: int) -> bool:
        return (removed_total() >= LEGACY_WORKSPACE_LIMIT or scanned >= _LEGACY_SCAN_LIMIT
                or monotonic() >= deadline)

    def leaf_outcome(ns_fd: int, namespace: str, label: str) -> str:
        info = os.stat(label, dir_fd=ns_fd, follow_symlinks=False)
        if not stat.S_ISDIR(info.st_mode) or not _SAFE_LABEL.fullmatch(label):
            return "unmanaged_entry"
        if label in labels:
            return "job_reference"
        if (namespace, label) in pairs or os.path.join(root_path, namespace, label) in paths:
            return "indexed"
        if not _old_owned(info, cutoff):
            return "recent"
        return "removed" if _remove_leaf(ns_fd, label, cutoff) else "not_metadata_leaf"

    # Shared, like every workspace repository access: only a home relocation
    # (exclusive) is held off, never a job or workspace operation.
    scanned = 0
    with ExitStack() as stack:
        try:
            stack.enter_context(base_maintenance_lock(runtime.parent, exclusive=False))
        except BaseMaintenanceBusy:
            summary["status"] = "skipped_busy"
            return summary
        root_fd = os.open(str(root), _DIR_FLAGS)
        stack.callback(os.close, root_fd)
        for namespace in sorted(os.listdir(root_fd)):
            if exhausted(scanned):
                summary["truncated"] = True
                break
            scanned += 1
            try:
                ns_info = os.stat(namespace, dir_fd=root_fd, follow_symlinks=False)
                if not stat.S_ISDIR(ns_info.st_mode) or not _SAFE_NAMESPACE.fullmatch(namespace):
                    keep("unmanaged_entry")
                    continue
                ns_fd = os.open(namespace, _DIR_FLAGS, dir_fd=root_fd)
            except OSError:
                keep("error")
                continue
            left = 0
            try:
                for label in sorted(os.listdir(ns_fd)):
                    if exhausted(scanned):
                        summary["truncated"] = True
                        left += 1
                        break
                    scanned += 1
                    try:
                        outcome = leaf_outcome(ns_fd, namespace, label)
                    except OSError:
                        outcome = "error"
                    if outcome == "removed":
                        summary["removed"] += 1
                    else:
                        left += 1
                        keep(outcome)
            finally:
                os.close(ns_fd)
            if (left == 0 and _old_owned(ns_info, cutoff)
                    and namespace not in indexed_namespaces):
                try:
                    os.rmdir(namespace, dir_fd=root_fd)
                    summary["removed_namespaces"] += 1
                except OSError:
                    pass
    return summary


def _remove_leaf(ns_fd: int, label: str, cutoff: float) -> bool:
    """Unlink an old owned ``workspace.json`` and remove its leaf, by descriptor."""
    leaf_fd = os.open(label, _DIR_FLAGS, dir_fd=ns_fd)
    try:
        if not _old_owned(os.fstat(leaf_fd), cutoff):
            return False
        names = os.listdir(leaf_fd)
        if names == ["workspace.json"]:
            info = os.stat("workspace.json", dir_fd=leaf_fd, follow_symlinks=False)
            if not (stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and _old_owned(info, cutoff)):
                return False
            os.unlink("workspace.json", dir_fd=leaf_fd)
        elif names:
            return False
    finally:
        os.close(leaf_fd)
    os.rmdir(label, dir_fd=ns_fd)
    return True


def _job_retention_pass(runtime: Path, *, remaining: float, monotonic: Callable[[], float],
                        clock: Callable = utc_now,
                        job_service_factory: Callable[[], Any] | None = None) -> dict[str, Any]:
    """Expire old terminal job data and stale legacy workspace leaves; never raises.

    Each part is bounded by count and time and isolated, so a failure is
    recorded here and never changes the run's outcome.
    """
    block: dict[str, Any] = {
        "ok": True, "retention_days": JOB_RETENTION_DAYS, "cleaned_jobs": 0,
        "failed_jobs": 0, "jobs_status": "complete", "jobs_truncated": False,
        "cleaned_legacy_workspaces": 0, "removed_legacy_namespaces": 0,
        "legacy_status": "complete", "legacy_kept": {}, "truncated": False,
    }
    if remaining < _MIN_REMOVAL_BUDGET:
        block.update(jobs_status="skipped", legacy_status="skipped",
                     reason="run_bound_exceeded")
        return block
    begin = monotonic()
    try:
        context = (nullcontext(job_service_factory()) if job_service_factory is not None
                   else _host_job_service(runtime))
        with context as service:
            if service is None:
                block["jobs_status"] = "skipped_foreign_runtime"
            else:
                swept = _sweep_jobs(service, monotonic=monotonic,
                                    deadline=begin + min(_JOB_RETENTION_BUDGET, remaining * 0.8))
                block.update(cleaned_jobs=swept["cleaned_jobs"], failed_jobs=swept["failed_jobs"],
                             jobs_truncated=swept["jobs_truncated"])
                if swept["failed_jobs"]:
                    block["jobs_status"] = "partial"
    except Exception as exc:
        block.update(ok=False, jobs_status="failed", error=type(exc).__name__[:64])
    try:
        now = clock()
        cutoff = now - timedelta(days=JOB_RETENTION_DAYS)
        left = remaining - (monotonic() - begin)
        legacy = _prune_legacy_workspaces(
            Path(runtime), cutoff=cutoff.timestamp(),
            cutoff_iso=cutoff.isoformat().replace("+00:00", "Z"),
            deadline=monotonic() + max(min(_LEGACY_BUDGET, left), 0.0), monotonic=monotonic)
        block.update(cleaned_legacy_workspaces=legacy["removed"],
                     removed_legacy_namespaces=legacy["removed_namespaces"],
                     legacy_status=legacy["status"], legacy_kept=legacy["kept"],
                     legacy_truncated=legacy["truncated"])
    except Exception as exc:
        block.update(ok=False, legacy_status="failed")
        block.setdefault("error", type(exc).__name__[:64])
    block["truncated"] = bool(block["jobs_truncated"] or block.get("legacy_truncated"))
    return block


def _storage_index_pass(runtime: Path) -> str:
    """Start the host's storage scan in its own unit when due; never raises.

    The walk reads only, and outlasts this run's bound on a large host, so it
    neither waits for a busy host nor counts in the run's outcome.
    """
    try:
        from ..index_refresh import start_if_due

        return start_if_due(runtime)
    except Exception:  # the run record must still be written
        return "unavailable"


def _hosted_pass(runtime: Path, run_id: str, remaining: float, *, allow_caddy: bool = False) -> dict[str, Any]:
    """Reap expired or merged temporary hosted targets; never raises."""
    try:
        from sandbox.hosting.lifetime import reaper

        with try_reclaim_guard(runtime=runtime, holder="cleanup_routine") as acquired:
            if not acquired:
                return {"ok": True, "status": "skipped_busy", "outcomes": []}
            return reaper.reap(runtime.parent, run_id=run_id, trigger=TRIGGER, confirm=True,
                               allow_caddy=allow_caddy,
                               budget_seconds=max(min(remaining / 2, 1500.0), 1.0))
    except Exception as exc:  # the workspace pass must still run
        return {"ok": False, "status": "failed", "error": type(exc).__name__, "outcomes": []}


def _wildcard_renewal_pass() -> dict[str, Any]:
    """Renew due shared wildcard certificates on this host; never raises."""
    try:
        from sandbox.hosting.front_door import wildcard_cert
        return wildcard_cert.renew_due()
    except Exception as exc:
        return {"ok": False, "error": type(exc).__name__, "zones": []}


__all__ = ["TRIGGER", "effective_exclusions", "run_routine"]
