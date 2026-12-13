"""Tiered, manifest-backed reclamation of managed host storage.

Policy lives in :mod:`sandbox.resources.reclaim` (pure, unit tested); host-side
evidence and mutation live in the shipped probe.  This service is the seam
between them: it classifies, plans, confirms, executes, and reports — and it
never decides a protection rule of its own, so there is exactly one place where
"may this be deleted" is answered.
"""

from __future__ import annotations

import fnmatch

from dataclasses import replace as _replace
from datetime import timedelta, timezone
import hashlib
import math
import secrets
import time
from typing import Any, Mapping

from . import reclaim as policy
from .models import (
    CleanupCandidate,
    CleanupItemOutcome,
    CleanupPlan,
    CleanupRun,
    StorageTarget,
    redact,
    utc_now,
)
from .plans import ResourcePlanError
from .service import ResourceError, result


_TERMINAL_ITEM_STATES = {"removed", "already_absent"}
# Every status the host probe reports for one candidate.
_PROBE_ITEM_STATES = frozenset({"removed", "skipped", "failed", "already_absent", "timed_out"})
# Spec 090: plans only their own execution path may run (see ReclaimService.plan).
EXECUTION_PURPOSES = frozenset({"keep_set"})
# Spec 090: a probe outcome that reports lost safety evidence stops a
# revalidated run (the evidence each reason names).
_PROBE_STOP_REASONS = {
    "mount_table_unreadable": "mount_table",
    "volume_evidence_unreadable": "container_engine",
    "container_evidence_unreadable": "container_engine",
    "workspace_ownership_unreadable": "workspace_ownership",
}


class EvidenceLost(RuntimeError):
    """Safety evidence became unreadable during apply (spec 090 FR-009)."""


def _probe_outcome_valid(row: Any, item: Mapping[str, Any]) -> bool:
    """Whether ``row`` is a complete probe account of submitted ``item``.

    The same ``seq`` and locator, a known status, a non-empty reason and a
    byte count that is absent or a non-negative integer. Anything less is an
    unknown outcome, never a removal.
    """
    if not isinstance(row, Mapping):
        return False
    seq = item.get("seq")
    if not isinstance(seq, int) or isinstance(seq, bool):
        return False
    row_seq = row.get("seq")
    if not isinstance(row_seq, int) or isinstance(row_seq, bool) or row_seq != seq:
        return False
    locator = row.get("locator")
    if not isinstance(locator, str) or not locator or locator != str(item.get("locator") or ""):
        return False
    status = row.get("status")
    if not isinstance(status, str) or status not in _PROBE_ITEM_STATES:
        return False
    reason = row.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        return False
    size = row.get("bytes")
    return size is None or (isinstance(size, int) and not isinstance(size, bool) and size >= 0)


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _to_cleanup_candidate(item: policy.ReclaimCandidate) -> CleanupCandidate:
    return CleanupCandidate(
        resource_id=item.identity(),
        kind=item.kind,
        locator=item.locator,
        locator_digest=_digest(item.locator),
        expected_owner_kind="workspace" if item.kind == "worktree" else "sandbox",
        expected_owner_id=item.display_name,
        expected_absence=(),
        expected_size_bytes=item.bytes,
        expected_reclaimable_bytes=item.bytes,
        evidence_digest=item.evidence_digest(),
    )


def _unknown_workspace_message(name: str | None, response: Mapping) -> str:
    """Say that no checkout has this name and, for a job label, which to use."""
    message = f"no checkout is named {name}; nothing was changed"
    checkouts = [item for item in response.get("checkouts") or ()
                 if policy.valid_lease_name(item)]
    if not checkouts:
        return message + ". Use the checkout name that workspace reap --dry-run lists"
    count = response.get("checkout_count")
    more = count - len(checkouts) if isinstance(count, int) and count > len(checkouts) else 0
    return (f"{message}. {name} is a job's workspace label; its jobs ran in: "
            + ", ".join(checkouts) + (f" and {more} more" if more else "")
            + ". Other jobs may use the same checkout")


class ReclaimService:
    """Classify, plan, and execute tiered reclamation for one target."""

    def __init__(self, provider, plan_store, *, target: StorageTarget | None = None,
                 clock=utc_now, monotonic=time.time) -> None:
        self.provider = provider
        self.plan_store = plan_store
        self._target = target
        self.clock = clock or utc_now
        self.monotonic = monotonic

    # -- evidence ---------------------------------------------------------

    def target(self) -> StorageTarget:
        if self._target is not None:
            return self._target
        # Remote adapters have a deterministic client-side fallback identity
        # before the host probe runs, but cleanup plans are keyed to the
        # authoritative host identity returned by that probe.  Let providers
        # that can resolve it do so before PlanStore.begin() compares a plan
        # target; otherwise a fresh process would reject its own remote plan.
        authoritative = getattr(self.provider, "authoritative_target", None)
        if callable(authoritative):
            return authoritative()
        return self.provider.target()

    def _evidence(self, *, budget_seconds: float,
                  directory_cache: str | None) -> tuple[dict, dict | None]:
        payload = self.provider.inventory(
            budget_seconds=budget_seconds, directory_cache=directory_cache,
        )
        block = payload.get("reclaim")
        if not isinstance(block, Mapping):
            raise ResourceError(
                "host reclaim inventory is unavailable",
                "reclaim_inventory_unavailable", retryable=True,
            )
        return dict(block), payload.get("capacity")

    def inventory(self, *, budget_seconds: float = 30,
                  directory_cache: str | None = None,
                  warn_ratio: float = policy.DEFAULT_WARN_RATIO,
                  critical_ratio: float = policy.DEFAULT_CRITICAL_RATIO,
                  auto_tier: str | None = None) -> dict:
        """Return the categorised report block for ``resources status``."""
        block, capacity = self._evidence(
            budget_seconds=budget_seconds, directory_cache=directory_cache,
        )
        return policy.build_report(
            block, capacity, now=self.monotonic(), warn_ratio=warn_ratio,
            critical_ratio=critical_ratio, auto_tier=auto_tier,
        )

    # -- scheduled monitor -----------------------------------------------

    @staticmethod
    def _monitor_policy(policy_config: Mapping[str, Any]) -> dict[str, Any]:
        """Validate the already-resolved monitor policy before host contact.

        Configuration resolution normally calls ``normalize_storage_monitor``.
        The service still validates the small set of values it consumes so a
        direct caller cannot bypass the safe-tier or threshold gate by handing
        in an arbitrary mapping.  In particular, the automatic tier is
        rejected before the provider is asked for an inventory.
        """
        if not isinstance(policy_config, Mapping):
            raise ResourceError(
                "storage monitor policy is invalid", "invalid_schedule_field",
            )

        def ratio(name: str, default: float) -> float:
            value = policy_config.get(name, default)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ResourceError(
                    f"storage monitor {name} is invalid", "invalid_threshold",
                )
            value = float(value)
            if not math.isfinite(value) or not 0 < value < 1:
                raise ResourceError(
                    f"storage monitor {name} is invalid", "invalid_threshold",
                )
            return value

        warn_ratio = ratio("warn_ratio", policy.DEFAULT_WARN_RATIO)
        critical_ratio = ratio("critical_ratio", policy.DEFAULT_CRITICAL_RATIO)
        auto_ratio_raw = policy_config.get("auto_ratio", critical_ratio)
        auto_ratio = critical_ratio if auto_ratio_raw is None else ratio(
            "auto_ratio", critical_ratio,
        )
        if critical_ratio > warn_ratio or auto_ratio > warn_ratio:
            raise ResourceError(
                "storage monitor thresholds are ordered incorrectly",
                "invalid_threshold_order",
            )

        auto_tier = policy_config.get("auto_tier", "safe")
        # Keep the policy module's public refusal code/message as the source of
        # truth while doing the check before any provider operation.
        if auto_tier != "safe":
            try:
                policy.disk_capacity_pressure(None, auto_tier=auto_tier)
            except policy.ReclaimPolicyError as exc:
                raise ResourceError(str(exc), exc.code) from None
            raise ResourceError("automatic reclamation is limited to the safe tier",
                                "invalid_auto_tier")

        auto_enabled = policy_config.get("auto_enabled", False)
        reap_enabled = policy_config.get("reap_enabled", False)
        if type(auto_enabled) is not bool or type(reap_enabled) is not bool:
            raise ResourceError(
                "storage monitor enable flags are invalid", "invalid_flag",
            )
        return {
            "warn_ratio": warn_ratio,
            "critical_ratio": critical_ratio,
            "auto_ratio": auto_ratio,
            "auto_enabled": auto_enabled,
            "auto_tier": auto_tier,
            "reap_enabled": reap_enabled,
            "reap_ttl": policy_config.get("reap_ttl"),
        }

    @staticmethod
    def _monitor_error(exc: Exception, fallback: str) -> dict[str, str]:
        """Return bounded, non-sensitive error evidence for a run record."""
        code = getattr(exc, "code", None)
        if not isinstance(code, str) or not code or len(code) > 64 \
                or any(char not in "abcdefghijklmnopqrstuvwxyz0123456789_"
                       for char in code):
            code = fallback
        try:
            message = redact(
                str(exc).replace("\n", " ").replace("\r", " ").strip()
            )
        except Exception:
            message = "operation failed"
        if not message:
            message = "operation failed"
        return {"code": code, "message": message[:240]}

    @staticmethod
    def _monitor_payload_error(payload: Mapping[str, Any] | None,
                               fallback: str) -> dict[str, str]:
        """Normalize a failed cleanup/reap envelope into bounded evidence."""
        error = payload.get("error") if isinstance(payload, Mapping) else None
        if not isinstance(error, Mapping):
            return {"code": fallback, "message": fallback.replace("_", " ")}
        code = str(error.get("code") or fallback)
        code = code.replace("\n", " ").replace("\r", " ")[:64]
        if not code:
            code = fallback
        message = redact(
            str(error.get("message") or fallback.replace("_", " "))
            .replace("\n", " ").replace("\r", " ")
        )
        return {"code": code, "message": message[:240]}

    @staticmethod
    def _monitor_reclaimed_bytes(payload: Mapping[str, Any] | None) -> int:
        data = payload.get("data") if isinstance(payload, Mapping) else None
        if not isinstance(data, Mapping):
            return 0
        for field in ("observed_reclaimed_bytes", "reclaimed_bytes"):
            value = data.get(field)
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                return value
        return 0

    @staticmethod
    def _monitor_candidate_count(payload: Mapping[str, Any] | None) -> int:
        data = payload.get("data") if isinstance(payload, Mapping) else None
        if not isinstance(data, Mapping):
            return 0
        candidates = data.get("candidates")
        if isinstance(candidates, (list, tuple)):
            return len(candidates)
        for field in ("planned_candidates", "processed_candidates"):
            value = data.get(field)
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                return value
        return 0

    def monitor(self, policy: Mapping[str, Any], *,
                trigger: str = "manual", dry_run: bool = False,
                budget_seconds: float = 900) -> dict:
        """Run one bounded storage-pressure monitor pass.

        The monitor owns orchestration only.  Capacity classification remains
        in :func:`sandbox.resources.reclaim.disk_capacity_pressure`, cleanup
        remains confirmation-gated through :meth:`cleanup`, and retention
        remains the existing :meth:`reap` path.  A monitor invocation always
        holds the persistent per-target guard and writes one last-run record
        after the evidence/actions have completed.
        """
        try:
            resolved = self._monitor_policy(policy)
        except ResourceError as exc:
            return result(False, "monitor", status="refused", error=exc)

        if trigger not in {"manual", "scheduled"}:
            return result(
                False, "monitor", status="refused",
                error=ResourceError("monitor trigger is invalid", "invalid_trigger"),
            )
        if (
            isinstance(budget_seconds, bool)
            or not isinstance(budget_seconds, (int, float))
            or not math.isfinite(float(budget_seconds))
            or not 0 < float(budget_seconds) <= 3600
        ):
            return result(
                False, "monitor", status="refused",
                error=ResourceError(
                    "budget must be between 0 and 3600 seconds", "invalid_budget",
                ),
            )
        if type(dry_run) is not bool:
            return result(
                False, "monitor", status="refused",
                error=ResourceError("dry_run must be a boolean", "invalid_flag"),
            )
        budget = float(budget_seconds)

        try:
            target = self.target()
            target_record = {"kind": target.kind, "name": target.name}
        except Exception as exc:
            error = self._monitor_error(exc, "target_unavailable")
            return result(
                False, "monitor", status="refused",
                error=ResourceError(error["message"], error["code"]),
            )

        # Imported lazily to keep the reclaim service usable by the existing
        # resource paths without making the record store a module dependency at
        # import time.
        from . import monitor as monitor_store

        try:
            lease = monitor_store.monitor_lock(target_record)
        except Exception as exc:
            error = self._monitor_error(exc, "lock_unavailable")
            return result(
                False, "monitor", status="refused", target=target,
                error=ResourceError(error["message"], error["code"]),
            )

        with lease:
            if not lease.acquired:
                return result(
                    True, "monitor", status="skipped", target=target,
                    data={"reason": "lock_held"},
                )

            errors: list[dict[str, str]] = []
            try:
                block, capacity = self._evidence(
                    budget_seconds=budget, directory_cache="cache_only",
                )
            except Exception as exc:
                block, capacity = {}, None
                errors.append(self._monitor_error(exc, "reclaim_inventory_unavailable"))

            # ``disk_capacity_pressure`` is the single classifier used by the
            # status and monitor surfaces.  The tier was checked above, so this
            # call cannot downgrade an unsafe setting after host contact.
            from . import reclaim as reclaim_policy

            try:
                pressure = reclaim_policy.disk_capacity_pressure(
                    capacity,
                    warn_ratio=resolved["warn_ratio"],
                    critical_ratio=resolved["critical_ratio"],
                    auto_tier=resolved["auto_tier"] if resolved["auto_enabled"] else None,
                    auto_ratio=resolved["auto_ratio"],
                )
            except Exception as exc:
                # A normalized policy should make this unreachable.  Keep the
                # run record fail-closed if a direct caller supplied a value
                # that the classifier cannot represent.
                errors.append(self._monitor_error(exc, "capacity_classification_failed"))
                pressure = reclaim_policy.disk_capacity_pressure(None)
                pressure.update({
                    "warn_ratio": resolved["warn_ratio"],
                    "critical_ratio": resolved["critical_ratio"],
                    "auto_ratio": resolved["auto_ratio"],
                })

            level = str(pressure.get("level") or "unknown")
            auto_eligible = bool(
                resolved["auto_enabled"] and pressure.get("auto_eligible")
            )
            auto = {
                "enabled": resolved["auto_enabled"],
                "eligible": auto_eligible,
                "tier": resolved["auto_tier"] if resolved["auto_enabled"] else None,
                "ran": False,
                "reclaimed_bytes": 0,
                "run_id": None,
                "reason": "disabled" if not resolved["auto_enabled"] else None,
            }

            if resolved["auto_enabled"] and not auto_eligible:
                auto["reason"] = (
                    "capacity_unknown" if level == "unknown"
                    else "threshold_not_reached"
                )
            elif resolved["auto_enabled"] and dry_run:
                auto["reason"] = "dry_run"
            elif auto_eligible:
                try:
                    cleanup_payload = self.cleanup(
                        tier="safe", confirm=True, trigger="scheduled_auto",
                        budget_seconds=budget,
                        directory_cache="cache_only",
                    )
                    auto["reclaimed_bytes"] = self._monitor_reclaimed_bytes(
                        cleanup_payload,
                    )
                    data = cleanup_payload.get("data")
                    if isinstance(data, Mapping) and isinstance(data.get("run_id"), str):
                        auto["run_id"] = data["run_id"]
                    action_status = str(cleanup_payload.get("status") or "")
                    if cleanup_payload.get("ok") is True:
                        auto["ran"] = True
                        if action_status == "completed":
                            auto["reason"] = "completed"
                        elif action_status == "partial":
                            auto["reason"] = "partial"
                        else:
                            auto["reason"] = action_status or "completed"
                    else:
                        auto["ran"] = False
                        failure = self._monitor_payload_error(
                            cleanup_payload, "cleanup_failed",
                        )
                        auto["reason"] = failure["code"]
                        errors.append(failure)
                except Exception as exc:
                    auto["reason"] = "cleanup_failed"
                    errors.append(self._monitor_error(exc, "cleanup_failed"))

            reap_dry_run = bool(dry_run or not resolved["reap_enabled"])
            reap = {
                "enabled": resolved["reap_enabled"],
                "dry_run": reap_dry_run,
                "candidates": 0,
                "reclaimed_bytes": 0,
                "reason": "dry_run" if reap_dry_run else None,
            }
            try:
                reap_payload = self.reap(
                    dry_run=reap_dry_run,
                    ttl=resolved["reap_ttl"],
                    confirm=not reap_dry_run,
                    budget_seconds=budget,
                    directory_cache="cache_only",
                )
                reap["candidates"] = self._monitor_candidate_count(reap_payload)
                reap["reclaimed_bytes"] = self._monitor_reclaimed_bytes(reap_payload)
                action_status = str(reap_payload.get("status") or "")
                if reap_payload.get("ok") is True:
                    if action_status in {"planned", "completed"}:
                        reap["reason"] = "dry_run" if reap_dry_run else "completed"
                    elif action_status == "partial":
                        reap["reason"] = "partial"
                    else:
                        reap["reason"] = action_status or "completed"
                else:
                    failure = self._monitor_payload_error(
                        reap_payload, "reap_failed",
                    )
                    reap["reason"] = failure["code"]
                    errors.append(failure)
            except Exception as exc:
                reap["reason"] = "reap_failed"
                errors.append(self._monitor_error(exc, "reap_failed"))

            try:
                stamped = self.clock().astimezone(timezone.utc)
                at = stamped.isoformat().replace("+00:00", "Z")
            except Exception:
                at = utc_now().isoformat().replace("+00:00", "Z")
            record = {
                "schema": 1,
                "target": target_record,
                "at": at,
                "trigger": trigger,
                "level": level if level in {"normal", "warning", "critical", "unknown"}
                else "unknown",
                "free_bytes": pressure.get("free_bytes"),
                "total_bytes": pressure.get("total_bytes"),
                "free_ratio": pressure.get("free_ratio"),
                "warn_ratio": resolved["warn_ratio"],
                "critical_ratio": resolved["critical_ratio"],
                "auto_ratio": resolved["auto_ratio"],
                "threshold_crossed": pressure.get("threshold_crossed"),
                "guidance": str(pressure.get("guidance") or "capacity is unmeasured; rerun with --refresh"),
                "auto": auto,
                "reap": reap,
                "inventory_status": str(block.get("status") or "unknown"),
                "errors": errors,
            }

            try:
                monitor_store.write_record(record)
            except Exception as exc:
                errors.append(self._monitor_error(exc, "record_write_failed"))
                record["errors"] = errors

            status = record["level"]
            ok = status in {"normal", "warning"} and not errors
            first_error = errors[0] if errors else None
            return result(
                ok, "monitor", status=status, target=target, data=record,
                error=(
                    ResourceError(first_error["message"], first_error["code"])
                    if first_error else None
                ),
            )

    # -- planning ---------------------------------------------------------

    def _selection(self, tier: str, *, budget_seconds: float,
                   directory_cache: str | None, exclude_kinds=(),
                   exclude_names=(), include_names=(), keep_set=None,
                   only_locators=None, block_hook=None,
                   selection_stats: dict | None = None) -> tuple:
        includes = tuple(item for item in (include_names or ()) if isinstance(item, str) and item)
        block, capacity = self._evidence(
            budget_seconds=budget_seconds, directory_cache=directory_cache,
        )
        if block_hook is not None:
            # Spec 090: the keep-set routine reads the probe's evidence
            # (completeness, hosted sites, entries) before selection, so its
            # lazy checks see the same inventory the plan is made from.
            keep_set = block_hook(block, capacity) or keep_set
        now = self.monotonic()
        selection = policy.tier_candidates(
            block, tier, now=now, hosted_sites=block.get("hosted_sites") or (),
            allow_unmeasured_names=includes,
            **({"keep_set": keep_set} if keep_set is not None else {}),
        )
        if only_locators is not None:
            # Spec 090 FR-016: a one-time operation narrows the plan to the
            # approved identities; it never adds anything.
            approved = frozenset(only_locators)
            selection = _replace(
                selection,
                candidates=tuple(
                    _replace(item, seq=index + 1) for index, item in enumerate(
                        item for item in selection.candidates if item.locator in approved)
                ),
                skipped=selection.skipped + tuple(
                    {
                        "kind": item.kind, "locator": item.locator,
                        "display_name": item.display_name, "class": item.lifecycle_class,
                        "reason": "not_approved", "bytes": item.bytes,
                    }
                    for item in selection.candidates if item.locator not in approved
                ),
            )
        def name_excluded(name: str) -> bool:
            return any(fnmatch.fnmatchcase(name, pattern) for pattern in exclude_names)

        # A workspace-scoped package volume belongs to its workspace: when the
        # workspace is excluded by name, its volume is too (spec 057 FR-013).
        excluded_workspaces = {
            str(item.display_name or "") for item in selection.candidates
            if item.kind == "worktree" and name_excluded(str(item.display_name or ""))
        }

        def excluded(item) -> bool:
            # Name globs let an operator keep whole projects (e.g. lenzora*)
            # out of a sweep; they only ever remove candidates.
            if item.kind in exclude_kinds or name_excluded(str(item.display_name or "")):
                return True
            if item.kind == "volume" and excluded_workspaces:
                match = policy.WORKSPACE_VOLUME_PATTERN.fullmatch(str(item.locator or ""))
                if match is not None and policy._workspace_matches(
                        match.group("workspace"), excluded_workspaces):
                    return True
            return False

        if exclude_kinds or exclude_names:
            kept = tuple(
                item for item in selection.candidates if not excluded(item)
            )
            dropped = tuple(
                {
                    "kind": item.kind, "locator": item.locator,
                    "display_name": item.display_name, "class": item.lifecycle_class,
                    "reason": "excluded_by_request", "bytes": item.bytes,
                }
                for item in selection.candidates if excluded(item)
            )
            selection = _replace(
                selection,
                candidates=tuple(
                    _replace(item, seq=index + 1)
                    for index, item in enumerate(kept)
                ),
                skipped=selection.skipped + dropped,
            )
        if includes:
            def name_included(name: str) -> bool:
                return any(fnmatch.fnmatchcase(name, pattern) for pattern in includes)

            included_workspaces = {
                str(item.display_name or "") for item in selection.candidates
                if item.kind == "worktree" and name_included(str(item.display_name or ""))
            }
            included_all_worktrees = included_workspaces | {
                str(row.get("display_name") or "") for row in selection.skipped
                if row.get("kind") == "worktree" and name_included(str(row.get("display_name") or ""))
            }

            def candidate_included(item) -> bool:
                if item.kind == "worktree":
                    return name_included(str(item.display_name or ""))
                if item.kind == "volume" and included_workspaces:
                    match = policy.WORKSPACE_VOLUME_PATTERN.fullmatch(str(item.locator or ""))
                    if match is not None and policy._workspace_matches(
                            match.group("workspace"), included_workspaces):
                        return True
                return False

            def skipped_included(row) -> bool:
                if row.get("kind") == "worktree":
                    return name_included(str(row.get("display_name") or ""))
                if row.get("kind") == "volume":
                    match = policy.WORKSPACE_VOLUME_PATTERN.fullmatch(str(row.get("locator") or ""))
                    if match is not None:
                        workspace = match.group("workspace")
                        if included_all_worktrees:
                            return bool(policy._workspace_matches(workspace, included_all_worktrees))
                        return name_included(workspace)
                return False

            omitted = (
                sum(1 for item in selection.candidates if not candidate_included(item))
                + sum(1 for row in selection.skipped if not skipped_included(row))
            )
            kept_candidates = tuple(
                _replace(item, seq=index + 1)
                for index, item in enumerate(
                    item for item in selection.candidates if candidate_included(item)
                )
            )
            kept_skipped = tuple(row for row in selection.skipped if skipped_included(row))
            totals = {name: 0 for name in policy.TIERS}
            for item in kept_candidates:
                for name in policy.TIERS[policy.tier_rank(item.tier):]:
                    totals[name] += item.bytes
            selection = _replace(
                selection,
                candidates=kept_candidates,
                skipped=kept_skipped,
                totals=totals,
            )
            if selection_stats is not None:
                selection_stats["selected_checkouts"] = list(includes)
                selection_stats["other_entries_omitted"] = omitted
        return selection, block, capacity

    def plan(self, tier: str, *, budget_seconds: float = 60,
             directory_cache: str | None = None, exclude_kinds=(),
             exclude_names=(), include_names=(), keep_set=None,
             only_locators=None, block_hook=None,
             execution_purpose: str | None = None, persist=None) -> dict:
        """Plan one tier.

        ``execution_purpose`` (spec 090) marks a plan that only its own path
        may execute: :meth:`cleanup` refuses it unless called with the same
        purpose and a revalidation callback, and refuses a plan without it
        when a purpose is asked for. ``persist`` (a callable) is asked after
        selection; when it returns false the plan is reported but not saved,
        so no executable plan exists (a preview, or missing safety evidence).
        """
        if execution_purpose is not None and execution_purpose not in EXECUTION_PURPOSES:
            return result(False, "plan", status="failed",
                          error=ResourceError("unknown plan execution purpose",
                                              "plan_purpose_invalid"))
        try:
            policy.tier_rank(tier)
        except policy.ReclaimPolicyError as exc:
            return result(False, "plan", status="failed",
                          error=ResourceError(str(exc), exc.code))
        selection_stats: dict = {}
        try:
            selection, block, _capacity = self._selection(
                tier, budget_seconds=budget_seconds,
                directory_cache=directory_cache, exclude_kinds=exclude_kinds,
                exclude_names=exclude_names, include_names=include_names,
                keep_set=keep_set, only_locators=only_locators,
                block_hook=block_hook, selection_stats=selection_stats,
            )
            target = self.target()
            evidence = {
                "deployment_inventory_complete": policy._deployment_inventory_complete(block),
                "engine_complete": policy._engine_complete(block),
            }
            stored = CleanupPlan.create(
                target, tier,
                tuple(_to_cleanup_candidate(item) for item in selection.candidates),
                selection.skipped,
                now=self.clock(),
                ttl=timedelta(minutes=60),
                metadata={
                    "candidates": [item.to_dict() for item in selection.candidates],
                    "workspace_ids": dict(block.get("workspace_ids") or {}),
                    "tier": tier,
                    **evidence,
                    **(selection_stats if selection_stats else {}),
                    **({"execution_purpose": execution_purpose}
                       if execution_purpose is not None else {}),
                },
            )
            persisted = persist is None or bool(persist())
            if persisted:
                self.plan_store.save(stored)
        except (ResourceError, ResourcePlanError, OSError, RuntimeError) as exc:
            error = exc if isinstance(exc, (ResourceError, ResourcePlanError)) else (
                ResourceError("reclaim plan failed", "cleanup_failed")
            )
            return result(False, "plan", status="failed", error=error)
        return result(
            True, "plan", status="planned", target=target,
            data={
                "plan_id": stored.plan_id if persisted else None,
                "persisted": persisted,
                **({"execution_purpose": execution_purpose}
                   if execution_purpose is not None else {}),
                "tier": tier,
                "expires_at": stored.to_dict(public=True)["expires_at"],
                "candidates": [item.to_dict() for item in selection.candidates],
                "skipped": list(selection.skipped),
                **(selection_stats if selection_stats else {}),
                "estimated_reclaimable_bytes": selection.estimated_bytes,
                "tier_totals": dict(selection.totals),
                "inventory_status": block.get("status"),
                "truncated": bool(block.get("truncated")),
                "unmeasured_count": int(block.get("unmeasured_count") or 0),
                # What the scheduled routine needs to decide whether a partial
                # inventory is still safe to act on: every entry listed and the
                # container evidence whole. Unmeasured sizes only skip entries.
                **evidence,
                "requires_confirmation": True,
                **({"keep_set": True, "index_available": block.get("index_available"),
                    "inventory_reason": block.get("reason")}
                   if keep_set is not None or block_hook is not None else {}),
            },
        )

    # -- execution --------------------------------------------------------

    def _check_purpose(self, plan_id: str, execution_purpose: str | None,
                       revalidate) -> None:
        """Spec 090: a purpose-bound plan runs only on its own path.

        A keep-set plan was made with keep-set evidence and is safe only with
        its per-item revalidation; ordinary tier cleanup never executes or
        resumes it, and the keep-set path never executes an ordinary plan.
        """
        stored = self.plan_store.load(plan_id)
        purpose = (stored.metadata or {}).get("execution_purpose")
        if purpose != execution_purpose:
            raise ResourcePlanError(
                "plan was made for another cleanup operation",
                "plan_purpose_mismatch",
            )
        if purpose is not None and revalidate is None:
            raise ResourcePlanError(
                "this plan runs only with per-item revalidation",
                "plan_purpose_mismatch",
            )

    def _load_for_execution(self, plan_id: str, target: StorageTarget, *,
                            execution_purpose: str | None = None,
                            revalidate=None):
        """Begin a plan, resuming one that a previous run left in progress."""
        self._check_purpose(plan_id, execution_purpose, revalidate)
        try:
            return self.plan_store.begin(
                plan_id, target, expected_scopes=policy.TIERS,
            ), False
        except ResourcePlanError as exc:
            if getattr(exc, "code", "") != "plan_already_used":
                raise
            stored = self.plan_store.load(plan_id)
            if stored.state != "in_progress":
                raise
            # An interrupted run is exactly the resumable case: the manifest
            # already records what it intended, and every candidate is
            # revalidated host-side before it is touched again.
            return stored, True

    def cleanup(self, *, tier: str | None = None, plan_id: str | None = None,
                confirm: bool = False, trigger: str = "manual",
                budget_seconds: float = 900,
                directory_cache: str | None = None,
                exclude_kinds=(), exclude_names=(), include_names=(),
                run_id: str | None = None, revalidate=None,
                execution_purpose: str | None = None,
                candidate_extra=None) -> dict:
        """Execute a plan.

        ``revalidate`` (spec 090) is asked about each planned candidate just
        before that candidate alone is submitted to the host, so every
        removal sees fresh evidence; it returns ``None`` to proceed or a skip
        reason. :class:`EvidenceLost` stops the run: nothing more is submitted
        and the outcome is partial, never a removal failure. A host answer
        that does not account for exactly the submitted item (an error, an
        exception, a missing or foreign outcome) stops the run the same way
        (``evidence_lost: probe_indeterminate``): that item is recorded as
        failed and every earlier outcome is kept.
        ``candidate_extra(item)`` adds keys to that item's host request (the
        exact teardown scope a workspace may remove). ``execution_purpose``
        must match the plan's own (see :meth:`plan`).
        """
        if not confirm:
            return result(
                False, "cleanup", status="refused",
                error=ResourceError(
                    "resource cleanup requires explicit confirmation",
                    "confirmation_required",
                ),
            )
        if not plan_id and not tier:
            return result(
                False, "cleanup", status="refused",
                error=ResourceError("--tier or --plan-id is required",
                                    "invalid_tier"),
            )
        if run_id is not None and (
            not isinstance(run_id, str)
            or len(run_id) != 32
            or any(char not in "0123456789abcdef" for char in run_id)
        ):
            return result(
                False, "cleanup", status="refused",
                error=ResourceError("run id must be 32 lowercase hex characters",
                                    "invalid_run_id"),
            )
        started = self.clock().astimezone(timezone.utc)
        try:
            if not plan_id:
                planned = self.plan(
                    tier, budget_seconds=min(budget_seconds, 120),
                    directory_cache=directory_cache, exclude_kinds=exclude_kinds,
                    exclude_names=exclude_names, include_names=include_names,
                )
                if not planned.get("ok"):
                    return {**planned, "action": "cleanup", "status": "refused"}
                plan_id = planned["data"]["plan_id"]
            if tier is not None or trigger == "web_panel":
                existing = self.plan_store.load(plan_id)
                if tier is not None and existing.scope != tier:
                    raise ResourcePlanError(
                        f"plan {plan_id} was made for tier {existing.scope!r}, not {tier!r}",
                        "plan_kind_mismatch",
                    )
                if trigger == "web_panel" and not all(
                    existing.metadata.get(key) is True
                    for key in ("deployment_inventory_complete", "engine_complete")
                ):
                    raise ResourcePlanError(
                        "Run a cleanup plan with complete inventory before applying it.",
                        "cleanup_inventory_incomplete",
                    )
            target = self.target()
            stored, resumed = self._load_for_execution(
                plan_id, target, execution_purpose=execution_purpose,
                revalidate=revalidate)
        except (ResourcePlanError, ResourceError, OSError, RuntimeError) as exc:
            error = exc if isinstance(exc, (ResourcePlanError, ResourceError)) else (
                ResourceError("cleanup target could not be resolved",
                              "cleanup_failed")
            )
            return result(False, "cleanup", status="refused", error=error)

        candidates = list((stored.metadata or {}).get("candidates") or ())
        workspace_ids = dict((stored.metadata or {}).get("workspace_ids") or {})
        # A caller-supplied id lets the scheduled routine name its manifest
        # before the host run starts (spec 057).
        run_id = run_id or secrets.token_hex(16)
        prechecked: list[CleanupItemOutcome] = []
        evidence_lost = None

        def request(item) -> dict:
            return {
                "seq": item.get("seq"),
                "kind": item.get("kind"),
                "locator": item.get("locator"),
                "bytes": item.get("bytes"),
                "class": item.get("class"),
                "tier": item.get("tier"),
                "reason": item.get("reason"),
                "expected_mtime": item.get("mtime"),
                "stop_containers": item.get("stop_containers") or [],
                **({"remove_containers": item["remove_containers"]}
                   if isinstance(item.get("remove_containers"), list) else {}),
                **(dict(candidate_extra(item) or {}) if candidate_extra is not None else {}),
            }

        def submit(batch, budget):
            return self.provider.reclaim(
                [request(item) for item in batch],
                run_id=run_id, trigger=trigger, workspace_ids=workspace_ids,
                budget_seconds=budget,
            )

        def skip(item, reason) -> None:
            prechecked.append(CleanupItemOutcome(
                str(item.get("locator") or "unknown"), "skipped",
                str(reason)[:64], 0, True, self.clock()))

        planned_all = candidates
        try:
            if revalidate is None:
                response = submit(candidates, budget_seconds)
            else:
                # Spec 090 FR-009: revalidate and submit one candidate at a
                # time, so no removal acts on evidence older than its own
                # check; the host-side guard and checks run for each one too.
                deadline = time.monotonic() + max(float(budget_seconds), 1.0)
                merged = {
                    "ok": True, "run_id": run_id, "manifest_path": None,
                    "outcomes": [], "budget_exhausted": False, "reconciled": {},
                }
                submitted = []
                for item in candidates:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        merged["budget_exhausted"] = True
                        break
                    reason = None
                    if evidence_lost is None:
                        try:
                            reason = revalidate(item)
                        except EvidenceLost as exc:
                            evidence_lost = str(exc) or "safety_evidence_lost"
                    if evidence_lost is not None:
                        reason = "stopped_" + evidence_lost
                    if reason:
                        skip(item, reason)
                        continue
                    try:
                        response = submit([item], max(deadline - time.monotonic(), 1.0))
                    except Exception:  # noqa: BLE001 -- an unknown answer stops the run
                        response = None
                    if (isinstance(response, Mapping) and response.get("ok") is not True
                            and response.get("reason") == "host_reclaim_busy"):
                        if not submitted:
                            merged = response
                            break
                        # Another reclaim or an apply took the host: stop here.
                        evidence_lost = "host_reclaim_busy"
                        skip(item, "stopped_host_reclaim_busy")
                        continue
                    if (isinstance(response, Mapping) and response.get("ok") is True
                            and response.get("outcomes") == [] and response.get("budget_exhausted")):
                        # The host's bound ran out before it reached this item.
                        merged["budget_exhausted"] = True
                        break
                    if (not isinstance(response, Mapping) or response.get("ok") is not True
                            or not isinstance(response.get("outcomes"), list)
                            or len(response["outcomes"]) != 1
                            or not _probe_outcome_valid(response["outcomes"][0], item)):
                        # What happened to this item is unknown: record it as
                        # failed, keep every earlier outcome and submit nothing
                        # more; the run is partial, never a plain success.
                        evidence_lost = "probe_indeterminate"
                        prechecked.append(CleanupItemOutcome(
                            str(item.get("locator") or "unknown"), "failed",
                            "probe_response_indeterminate", 0, False, self.clock()))
                        continue
                    submitted.append(item)
                    stop = _PROBE_STOP_REASONS.get(response["outcomes"][0].get("reason"))
                    if stop is not None:
                        # The host lost safety evidence for this item: keep
                        # its outcome and every earlier one, submit nothing
                        # more; later items are stopped_<evidence>.
                        evidence_lost = stop
                    merged["manifest_path"] = response.get("manifest_path") or merged["manifest_path"]
                    merged["outcomes"].extend(response.get("outcomes") or ())
                    merged["budget_exhausted"] = (merged["budget_exhausted"]
                                                  or bool(response.get("budget_exhausted")))
                    if isinstance(response.get("reconciled"), Mapping):
                        merged["reconciled"] = dict(response["reconciled"])
                    merged.setdefault("capacity_before", response.get("capacity_before"))
                    merged["capacity_after"] = response.get("capacity_after")
                    if merged["budget_exhausted"]:
                        break
                response = merged
                candidates = submitted
        except Exception:
            self._finish(stored.plan_id, "indeterminate")
            return result(
                False, "cleanup", status="indeterminate", target=stored.target,
                error=ResourceError(
                    "cleanup outcome is indeterminate; rescan before any retry",
                    "plan_indeterminate",
                ),
            )
        if (isinstance(response, Mapping) and response.get("ok") is not True
                and response.get("reason") == "host_reclaim_busy"):
            # Another reclaim or a host apply transaction holds the host.  The
            # probe refused before writing any manifest line, so nothing ran;
            # the plan stays begun and the same plan id can be retried.
            detail = response.get("detail")
            return result(
                False, "cleanup", status="skipped", target=stored.target,
                data={
                    "plan_id": stored.plan_id, "run_id": run_id,
                    "trigger": trigger,
                    "detail": detail if detail in {"guard", "apply_transaction"}
                    else "guard",
                },
                error=ResourceError(
                    "another reclaim or host apply is in progress on the host",
                    "host_reclaim_busy", retryable=True,
                ),
            )
        if not isinstance(response, Mapping) or response.get("ok") is not True:
            reason = (response or {}).get("reason") if isinstance(response, Mapping) else None
            self._finish(stored.plan_id, "indeterminate")
            return result(
                False, "cleanup", status="indeterminate", target=stored.target,
                error=ResourceError(
                    f"host refused the reclaim run: {reason or 'unknown'}",
                    "reclaim_refused",
                ),
            )

        outcomes = list(prechecked)
        by_seq = {item.get("seq"): item for item in candidates}
        reclaimed = 0
        indeterminate = bool(response.get("budget_exhausted"))
        for item in response.get("outcomes") or ():
            planned_item = by_seq.get(item.get("seq")) or {}
            status = str(item.get("status") or "failed")
            if status == "removed":
                reclaimed += int(item.get("bytes") or 0)
            if status == "timed_out":
                indeterminate = True
            outcomes.append(CleanupItemOutcome(
                str(planned_item.get("locator") or item.get("locator") or "unknown"),
                status if status in {
                    "removed", "skipped", "failed", "timed_out", "already_absent",
                } else "failed",
                str(item.get("reason") or "cleanup_failed"),
                int(item.get("bytes") or 0),
                status == "skipped",
                self.clock(),
            ))
        run_status = (
            "indeterminate" if indeterminate
            else "partial" if any(
                item.status not in _TERMINAL_ITEM_STATES for item in outcomes
            ) or len(outcomes) < len(planned_all)
            else "completed"
        )
        run = CleanupRun(
            run_id=run_id,
            plan_id=stored.plan_id,
            target=stored.target,
            status=run_status,
            started_at=started,
            completed_at=self.clock().astimezone(timezone.utc),
            planned_bytes=stored.estimated_reclaimable_bytes,
            observed_reclaimed_bytes=reclaimed,
            outcomes=tuple(outcomes),
            capacity_before=response.get("capacity_before"),
            capacity_after=response.get("capacity_after"),
            drift=None,
        )
        try:
            self.plan_store.record_run(run)
        except ResourcePlanError:
            pass
        self._finish(stored.plan_id,
                     "indeterminate" if indeterminate or evidence_lost == "probe_indeterminate"
                     else "completed")
        payload = run.to_dict()
        payload.update({
            "tier": stored.scope,
            "resumed": resumed,
            "trigger": trigger,
            "manifest_path": response.get("manifest_path"),
            "reconciled": response.get("reconciled"),
            "budget_exhausted": bool(response.get("budget_exhausted")),
            "planned_candidates": len(planned_all),
            "processed_candidates": len(outcomes),
        })
        if revalidate is not None:
            payload["revalidated_skips"] = len(prechecked)
            payload["evidence_lost"] = evidence_lost
        if (stored.metadata or {}).get("selected_checkouts"):
            payload["selected_checkouts"] = list(stored.metadata["selected_checkouts"])
            payload["other_entries_omitted"] = int(stored.metadata.get("other_entries_omitted") or 0)
            if stored.exclusions:
                payload["skipped"] = list(stored.exclusions)
        return result(
            not indeterminate, "cleanup", status=run_status,
            target=stored.target, data=payload,
            error=ResourceError(
                "cleanup outcome is indeterminate; rescan before any retry",
                "plan_indeterminate",
            ) if indeterminate else None,
        )

    def _finish(self, plan_id: str, state: str) -> None:
        try:
            self.plan_store.finish(plan_id, state)
        except ResourcePlanError:
            pass

    # -- retention --------------------------------------------------------

    def release(self, name: str) -> dict:
        if not policy.valid_lease_name(name):
            return result(False, "release", status="failed",
                          error=ResourceError("workspace name is invalid",
                                              "workspace_identity_invalid"))
        response = self.provider.lease("release", name=name)
        return self._lease_result("release", name, response)

    def unrelease(self, name: str) -> dict:
        """Remove a workspace's release or ttl, back to the default window."""
        if not policy.valid_lease_name(name):
            return result(False, "release", status="failed",
                          error=ResourceError("workspace name is invalid",
                                              "workspace_identity_invalid"))
        response = self.provider.lease("clear", name=name)
        return self._lease_result("release", name, response, extra={"undone": True})

    def set_ttl(self, name: str, duration: str) -> dict:
        if not policy.valid_lease_name(name):
            return result(False, "ttl", status="failed",
                          error=ResourceError("workspace name is invalid",
                                              "workspace_identity_invalid"))
        try:
            seconds = policy.parse_duration(duration)
        except policy.ReclaimPolicyError as exc:
            return result(False, "ttl", status="failed",
                          error=ResourceError(str(exc), exc.code))
        expires_at = policy.iso(
            self.clock().astimezone(timezone.utc) + timedelta(seconds=seconds)
        )
        response = self.provider.lease("set", name=name, expires_at=expires_at)
        return self._lease_result("ttl", name, response,
                                  extra={"expires_at": expires_at,
                                         "ttl_seconds": seconds})

    def leases(self) -> dict:
        response = self.provider.lease("list")
        return self._lease_result("leases", None, response)

    def _lease_result(self, action: str, name: str | None, response,
                      extra: dict | None = None) -> dict:
        if not isinstance(response, Mapping) or response.get("ok") is not True:
            reason = (response or {}).get("reason") if isinstance(response, Mapping) else None
            if reason == "workspace_not_found":
                return result(False, action, status="refused", error=ResourceError(
                    _unknown_workspace_message(name, response), reason))
            if reason == "lease_not_found":
                return result(False, action, status="refused", error=ResourceError(
                    f"{name} has no release or ttl to undo", reason))
            return result(False, action, status="failed",
                          error=ResourceError(
                              f"workspace lease operation failed: {reason or 'unknown'}",
                              str(reason or "lease_failed")))
        data = {"name": name, "leases": response.get("leases") or {}}
        data.update(extra or {})
        return result(True, action, status="ok", target=self.target(), data=data)

    def reap(self, *, dry_run: bool = True, ttl: str | None = None,
             confirm: bool = False, budget_seconds: float = 900,
             directory_cache: str | None = None, tier: str = "all",
             exclude_names=(), include_names=(), trigger: str = "reap") -> dict:
        """Reclaim expired, not-in-use workspaces and one-shot base targets.

        ``trigger`` names the caller in the deletion manifest; the scheduled
        routine passes ``scheduled_routine`` (spec 057).
        """
        if ttl is not None:
            try:
                policy.parse_duration(ttl)
            except policy.ReclaimPolicyError as exc:
                return result(False, "reap", status="failed",
                              error=ResourceError(str(exc), exc.code))
        if dry_run:
            planned = self.plan(tier, budget_seconds=min(budget_seconds, 120),
                                directory_cache=directory_cache,
                                exclude_kinds=("runtime",), exclude_names=exclude_names,
                                include_names=include_names)
            if planned.get("ok"):
                planned["action"] = "reap"
                planned["data"]["dry_run"] = True
            return planned
        if not confirm:
            return result(
                False, "reap", status="refused",
                error=ResourceError("workspace reap requires --confirm",
                                    "confirmation_required"),
            )
        outcome = self.cleanup(tier=tier, confirm=True, trigger=trigger,
                               budget_seconds=budget_seconds,
                               directory_cache=directory_cache,
                               exclude_kinds=("runtime",), exclude_names=exclude_names,
                               include_names=include_names)
        outcome["action"] = "reap"
        return outcome


class _RemoteReclaimProvider:
    """Adapt :class:`RemoteResourceAdapter` to the reclaim provider seam."""

    def __init__(self, adapter) -> None:
        self.adapter = adapter

    def target(self) -> StorageTarget:
        return self.adapter.target()

    def authoritative_target(self) -> StorageTarget:
        resolver = getattr(self.adapter, "authoritative_target", None)
        if callable(resolver):
            return resolver()
        return self.adapter.target()

    def inventory(self, *, budget_seconds: float,
                  directory_cache: str | None) -> dict:
        snapshot = self.adapter.observe(
            thorough=False, budget_seconds=budget_seconds, progress=None,
            # Reclaim authority comes from lifecycle, workspace, engine, and
            # deployment evidence. Deep capacity attribution is status-only
            # work and must not consume the planning deadline first.
            focus=None, deep=False,
            directory_cache=directory_cache or "auto",
        )
        return {
            "capacity": snapshot.capacity,
            "reclaim": getattr(snapshot, "reclaim", None),
        }

    def reclaim(self, candidates, **kwargs) -> dict:
        return self.adapter.reclaim(candidates, **kwargs)

    def lease(self, op, **kwargs) -> dict:
        return self.adapter.lease(op, **kwargs)


class _LocalReclaimProvider:
    """Adapt the local probe runner to the same seam."""

    def __init__(self, probe, target: StorageTarget) -> None:
        self.probe = probe
        self._target = target

    def target(self) -> StorageTarget:
        return self._target

    def inventory(self, *, budget_seconds: float,
                  directory_cache: str | None) -> dict:
        payload = self.probe.observe_reclaim(
            budget_seconds=budget_seconds,
            directory_cache=directory_cache or "auto",
        )
        return {
            "capacity": payload.get("capacity"),
            "reclaim": payload.get("reclaim"),
        }

    def reclaim(self, candidates, **kwargs) -> dict:
        return self.probe.reclaim(candidates, **kwargs)

    def lease(self, op, **kwargs) -> dict:
        return self.probe.lease(op, **kwargs)


__all__ = [
    "ReclaimService", "_LocalReclaimProvider", "_RemoteReclaimProvider",
]
