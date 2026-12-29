"""Host-wide resource monitoring and confirmation-gated cleanup."""

from __future__ import annotations

import argparse
import json
import math
import shlex
import signal
import threading
import time
from contextlib import contextmanager

from sandbox.config.storage_monitor import StorageMonitorConfigError
from sandbox.registry import CommandSpec, register_specs
from sandbox.resources.context import (
    host_memory_plan, host_memory_status, node_store_service, reclaim_service,
    resource_service,
)
from sandbox.resources.models import resource_cancellation_signal, redact
from sandbox.resources.monitor import record_path, resolve_policy


# The remote resource endpoint gets a bounded supervisor grace window after
# the provider budget. Reserve that window inside the CLI's end-to-end plan
# deadline so a synchronous caller receives a typed result before its own
# requested budget expires.
_REMOTE_PLAN_TRANSPORT_GRACE_SECONDS = 5.0


@contextmanager
def _status_cancellation(initial=False):
    """Own one request signal and translate SIGINT without killing evidence."""
    request_signal = resource_cancellation_signal(initial)
    installed = threading.current_thread() is threading.main_thread()
    previous = None
    if installed:
        previous = signal.getsignal(signal.SIGINT)

        def cancel_request(_signum, _frame):
            request_signal.cancel()

        signal.signal(signal.SIGINT, cancel_request)
    try:
        yield request_signal
    finally:
        if installed:
            signal.signal(signal.SIGINT, previous)


def _remaining_status_budget(args, requested_budget: float) -> float:
    """Return provider time left in the CLI's end-to-end status budget."""
    deadline = getattr(args, "_invocation_deadline_monotonic", None)
    requested = float(requested_budget)
    if (
        deadline is None
        or not math.isfinite(requested)
        or requested <= 0
        or requested > 3600
    ):
        # Preserve ResourceService's validation and direct-call compatibility.
        return requested_budget
    remaining = float(deadline) - time.monotonic()
    return min(requested, max(remaining, 0.0))


def _restore_requested_budget(payload: dict, requested_budget: float) -> None:
    """Keep the public scan contract about the user's requested budget."""
    data = payload.get("data")
    if isinstance(data, dict) and "budget_seconds" in data:
        data["budget_seconds"] = float(requested_budget)


def _budget_exhausted_payload(requested_budget: float, action: str = "status") -> dict:
    from sandbox.resources.service import ResourceError, result

    return result(
        False,
        action,
        status="timed_out",
        data={"budget_seconds": float(requested_budget)},
        error=ResourceError(
            "resource measurement budget was exhausted during CLI initialization",
            "overall_budget_exhausted",
            retryable=True,
        ),
    )


def _monitor_target(remote: str | None) -> dict[str, str]:
    """Return the public target descriptor used for CLI-side refusals."""
    if remote:
        return {"kind": "remote", "name": str(remote)}
    return {"kind": "local", "name": "local"}


def _monitor_error(exc: Exception, fallback: str) -> dict[str, object]:
    """Bound and redact policy/service errors before they reach the renderer."""
    code = getattr(exc, "code", None)
    if (
        not isinstance(code, str)
        or not code
        or len(code) > 64
        or any(char not in "abcdefghijklmnopqrstuvwxyz0123456789_" for char in code)
    ):
        code = fallback
    message = str(exc).replace("\r", " ").replace("\n", " ").strip()
    if not message:
        message = fallback.replace("_", " ")
    return {
        "code": code,
        "message": message[:240],
        "retryable": bool(getattr(exc, "retryable", False)),
    }


def _monitor_refusal(remote: str | None, exc: Exception, fallback: str) -> dict:
    """Build the standard monitor envelope without constructing a service."""
    return {
        "schema_version": 1,
        "ok": False,
        "action": "monitor",
        "status": "refused",
        "target": _monitor_target(remote),
        "data": {},
        "error": _monitor_error(exc, fallback),
    }


def _monitor_invalid_mode(args) -> dict | None:
    """Reject options that belong to status/plan/cleanup before policy lookup."""
    invalid = (
        ("--scope", getattr(args, "scope", None) is not None),
        ("--tier", getattr(args, "tier", None) is not None),
        ("--node-store-family", getattr(args, "node_store_family", None) is not None),
        ("--plan-id", getattr(args, "plan_id", None) is not None),
        ("--confirm", bool(getattr(args, "confirm", False))),
        ("--thorough", bool(getattr(args, "thorough", False))),
        ("--deep", bool(getattr(args, "deep", False))),
        ("--fast", bool(getattr(args, "fast", False))),
        ("--refresh", bool(getattr(args, "refresh", False))),
        ("--cancelled", bool(getattr(args, "cancelled", False))),
    )
    for flag, present in invalid:
        if present:
            from sandbox.resources.service import ResourceError
            return _monitor_refusal(
                getattr(args, "remote", None),
                ResourceError(
                    f"{flag} is valid only for resources status, plan, or cleanup",
                    "invalid_mode",
                ),
                "invalid_mode",
            )
    return None


def _schedule_target(remote: str | None) -> dict[str, str]:
    """Return the safe, display-only target descriptor for a schedule plan."""
    if remote:
        return {"kind": "remote", "name": str(remote)}
    return {"kind": "local", "name": "local"}


def _schedule_envelope(
    remote: str | None,
    *,
    ok: bool,
    status: str,
    data: dict | None = None,
    error: Exception | None = None,
) -> dict:
    code = getattr(error, "code", None) if error is not None else None
    message = str(error).replace("\r", " ").replace("\n", " ").strip() if error else ""
    if error is not None and (not isinstance(code, str) or not code):
        code = "schedule_failed"
    return {
        "schema_version": 1,
        "ok": bool(ok),
        "action": "schedule",
        "status": status,
        "target": _schedule_target(remote),
        "data": data or {},
        "error": None if error is None else {
            "code": code,
            "message": message[:240] or "schedule failed",
            "retryable": bool(getattr(error, "retryable", False)),
        },
    }


def _schedule_invalid_mode(args) -> dict | None:
    """Reject non-schedule options before policy or scheduler resolution."""
    from sandbox.resources.schedule import ScheduleError

    invalid = (
        ("--scope", getattr(args, "scope", None) is not None),
        ("--tier", getattr(args, "tier", None) is not None),
        ("--plan-id", getattr(args, "plan_id", None) is not None),
        ("--thorough", bool(getattr(args, "thorough", False))),
        ("--deep", bool(getattr(args, "deep", False))),
        ("--fast", bool(getattr(args, "fast", False))),
        ("--refresh", bool(getattr(args, "refresh", False))),
        ("--cancelled", bool(getattr(args, "cancelled", False))),
        ("--detach", bool(getattr(args, "detach", False))),
        ("--request-id", bool(getattr(args, "request_id", None))),
        ("--scheduled", bool(getattr(args, "scheduled", False))),
        ("--dry-run", bool(getattr(args, "dry_run", False))),
    )
    for flag, present in invalid:
        if present:
            return _schedule_envelope(
                getattr(args, "remote", None),
                ok=False,
                status="refused",
                error=ScheduleError(
                    f"{flag} is valid only for resources status, plan, cleanup, or monitor",
                    "invalid_mode",
                ),
            )
    if bool(getattr(args, "activate", False)) and bool(getattr(args, "deactivate", False)):
        return _schedule_envelope(
            getattr(args, "remote", None),
            ok=False,
            status="refused",
            error=ScheduleError(
                "--activate and --deactivate are mutually exclusive",
                "invalid_mode",
            ),
        )
    if bool(getattr(args, "confirm", False)) and not (
        bool(getattr(args, "activate", False)) or bool(getattr(args, "deactivate", False))
    ):
        return _schedule_envelope(
            getattr(args, "remote", None),
            ok=False,
            status="refused",
            error=ScheduleError(
                "--confirm requires --activate or --deactivate",
                "invalid_mode",
            ),
        )
    return None


def _run_schedule(args) -> dict:
    """Render or explicitly transition one local storage-monitor schedule."""
    from sandbox.resources.schedule import (
        ScheduleError,
        activate,
        build_schedule_plan,
        deactivate_installed,
        legacy_launchd_plist,
    )

    invalid = _schedule_invalid_mode(args)
    if invalid is not None:
        return invalid
    remote = getattr(args, "remote", None)
    activating = bool(getattr(args, "activate", False))
    deactivating = bool(getattr(args, "deactivate", False))
    if (activating or deactivating) and not bool(getattr(args, "confirm", False)):
        operation = "activating" if activating else "deactivating"
        return _schedule_envelope(
            remote, ok=False, status="refused",
            error=ScheduleError(
                f"{operation} a storage-monitor timer is a protected operation; re-run with --confirm",
                "protected_operation",
            ),
        )
    if deactivating:
        # Removal authority comes from the explicit confirmation plus the
        # persisted installed-plan receipt.  Current remote policy may have
        # changed or the remote may have been removed entirely.
        return deactivate_installed(
            _schedule_target(remote), confirm=True,
        )
    try:
        # Policy resolution validates the named remote but never constructs a
        # host-facing service.  A schedule therefore remains install-local.
        policy = resolve_policy(remote)
        plan = build_schedule_plan(policy, _schedule_target(remote))
    except Exception as exc:
        return _schedule_envelope(remote, ok=False, status="refused", error=exc)
    if activating:
        return activate(plan, confirm=True)
    data = dict(plan)
    legacy = legacy_launchd_plist(plan["target"]) if plan["platform"] == "launchd" else None
    if legacy is not None:
        # Reported here, never in the plan: plans become install receipts.
        data["legacy_installed"] = [legacy]
    return _schedule_envelope(remote, ok=True, status="planned", data=data)


def _run_monitor(args) -> dict:
    """Resolve monitor policy, then invoke the host-facing monitor service."""
    invalid = _monitor_invalid_mode(args)
    if invalid is not None:
        return invalid

    remote = getattr(args, "remote", None)
    # This must remain before service construction: policy refusals (including
    # unknown targets and unsafe automatic tiers) are local and host-free.
    try:
        policy = resolve_policy(remote)
    except (StorageMonitorConfigError, ValueError, OSError) as exc:
        return _monitor_refusal(remote, exc, "policy_resolution_failed")
    except Exception as exc:
        return _monitor_refusal(remote, exc, "policy_resolution_failed")

    try:
        service = reclaim_service(remote)
        payload = service.monitor(
            policy,
            trigger="scheduled" if bool(getattr(args, "scheduled", False)) else "manual",
            dry_run=bool(getattr(args, "dry_run", False)),
            budget_seconds=(
                args.budget if getattr(args, "budget", None) is not None else 900
            ),
        )
    except Exception as exc:
        return _monitor_refusal(remote, exc, "monitor_service_failed")
    if not isinstance(payload, dict) or payload.get("action") != "monitor":
        from sandbox.resources.service import ResourceError
        return _monitor_refusal(
            remote,
            ResourceError("monitor returned an invalid result", "monitor_result_invalid"),
            "monitor_result_invalid",
        )
    return payload


def configure_parser(parser) -> None:
    parser.description = "Monitor host storage and safely clean managed resources"
    parser.add_argument(
        "action", choices=("status", "plan", "cleanup", "monitor", "schedule", "routine",
                           "swap-status", "swap-plan", "swap-apply", "swap-history", "swap-disable",
                           "pin", "unpin", "pins")
    )
    parser.add_argument(
        "name", nargs="?", default=None,
        help="pin/unpin only: the item name to keep out of every cleanup pass "
             "(a deploy-src entry, volume, image tag, /tmp entry or build_cache)",
    )
    parser.add_argument("--remote", default=None, help="configured remote name")
    parser.add_argument("--scope", choices=("cache", "stale"), default=None)
    parser.add_argument("--resource-id", action="append", default=None,
                        help="exact resource id to include in a scope plan or cleanup; repeat for a subset")
    parser.add_argument("--stop-at-available-bytes", type=int, default=None,
                        help="stop cleanup when the bound filesystem has this many available bytes")
    parser.add_argument("--capacity-scope-id", default=None,
                        help="exact capacity/filesystem id for the cleanup stop target")
    parser.add_argument(
        "--tier",
        choices=("safe", "tmp", "all"),
        default=None,
        help=(
            "tiered reclamation of managed deployment storage; strictly nested "
            "(safe subset of tmp subset of all)"
        ),
    )
    parser.add_argument("--thorough", action="store_true")
    parser.add_argument(
        "--deep",
        action="store_true",
        help="run bounded filesystem, deleted-open, and engine attribution",
    )
    parser.add_argument(
        "--fast",
        action="store_true",
        help=(
            "always-available attribution: capacity plus the cached host "
            "directory index, with no disk walk and no engine inventory"
        ),
    )
    parser.add_argument(
        "--refresh",
        action="store_true",
        help="rebuild the cached host directory index instead of reusing it",
    )
    parser.add_argument("--budget", type=float, default=None)
    parser.add_argument(
        "--cancelled",
        action="store_true",
        help="express a pre-cancelled status request (for non-interactive callers)",
    )
    parser.add_argument(
        "--detach",
        action="store_true",
        help=(
            "status only: accept a durable host-level scan and return a job id "
            "for polling"
        ),
    )
    parser.add_argument(
        "--request-id",
        default=None,
        help="status-only replay-safe idempotency key required with --detach",
    )
    # Internal worker entrypoint used by the durable detached resource scan.
    # It is intentionally hidden: users submit with --detach and observe with
    # job-status/job-output rather than invoking the worker directly.
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--plan-id", default=None)
    parser.add_argument(
        "--size-gib", type=int, default=None,
        help="swap-plan only: requested swap size from 1 through 8 GiB (default 4)",
    )
    parser.add_argument(
        "--node-store-family", default=None,
        help="exact canonical Compose family for named node-store plan/apply",
    )
    parser.add_argument(
        "--since",
        default=None,
        help="swap-history only: ISO-8601 UTC start timestamp",
    )
    parser.add_argument(
        "--until",
        default=None,
        help="swap-history only: ISO-8601 UTC end timestamp",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="swap-history only: maximum number of samples (1-1000, default 288)",
    )
    parser.add_argument("--confirm", action="store_true")
    parser.add_argument(
        "--scheduled",
        action="store_true",
        help="record this monitor invocation as a scheduled trigger",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="observe capacity and retention candidates without deleting",
    )
    parser.add_argument(
        "--activate",
        action="store_true",
        help="schedule only: install and enable the rendered monitor unit (requires --confirm)",
    )
    parser.add_argument(
        "--deactivate",
        action="store_true",
        help="schedule only: disable and remove the rendered monitor unit (requires --confirm)",
    )
    parser.add_argument(
        "--status", dest="routine_status", action="store_true",
        help="routine only: show the remote cleanup routine and its run history",
    )
    parser.add_argument(
        "--enable", dest="routine_enable", action="store_true",
        help="routine only: install or replace the remote cleanup timer (requires --confirm)",
    )
    parser.add_argument(
        "--disable", dest="routine_disable", action="store_true",
        help="routine only: remove the remote cleanup timer, keeping history (requires --confirm)",
    )
    # Host-only entry point invoked by the routine's systemd timer unit.
    parser.add_argument("--routine-run", dest="routine_run", action="store_true",
                        help=argparse.SUPPRESS)
    parser.add_argument(
        "--routine-preview", dest="routine_preview", action="store_true",
        help="routine only, on the host: plan the keep-set routine and attribute the disk; "
             "removes nothing and writes a preview file for --routine-apply-preview",
    )
    parser.add_argument(
        "--routine-apply-preview", dest="routine_apply_preview", default=None,
        metavar="PLAN_ID",
        help="routine only, on the host: one-time removal of the identities in --select-file "
             "from that preview (requires --confirm); every rule is re-applied",
    )
    parser.add_argument(
        "--select-file", dest="select_file", default=None, metavar="PATH",
        help="--routine-apply-preview only: approved item identities (JSON list or one per line)",
    )
    parser.add_argument(
        "--local", dest="pin_local", action="store_true",
        help="pin/unpin/pins only: act on this host's pins (the default; --remote is refused)",
    )
    parser.add_argument(
        "--cadence", default=None,
        help="routine --enable only: systemd calendar expression (default daily)",
    )
    parser.add_argument(
        "--timeout", dest="routine_timeout", default=None,
        help="routine --enable only: run time bound as a systemd time span "
             "(default: the remote's storage-monitor schedule_timeout)",
    )
    parser.add_argument(
        "--exclude", dest="routine_exclude", action="append", default=None,
        metavar="GLOB",
        help="routine --enable only: keep workspaces whose name matches GLOB (repeatable)",
    )
    parser.add_argument("--json", action="store_true")


# -- scheduled cleanup routine (spec 057) ------------------------------------

_ROUTINE_FLAGS = (
    ("--status", "routine_status"),
    ("--enable", "routine_enable"),
    ("--disable", "routine_disable"),
    ("--routine-run", "routine_run"),
    ("--routine-preview", "routine_preview"),
    ("--routine-apply-preview", "routine_apply_preview"),
    ("--cadence", "cadence"),
    ("--timeout", "routine_timeout"),
    ("--exclude", "routine_exclude"),
    ("--select-file", "select_file"),
)
_ROUTINE_MODES = 6


def _routine_adapter(remote: str):
    from sandbox.resources.remote import RemoteResourceAdapter

    return RemoteResourceAdapter(remote)


def _routine_revision() -> str:
    from sandbox.core._remote import _remote_mcp_runtime_revision

    return _remote_mcp_runtime_revision()


def _routine_strict_refusal(remote: str, adapter) -> dict | None:
    """Strict mode keeps the exact-revision rule for enable (spec 061 FR-008).

    Without strict mode the host accepts any operator revision (decision
    0014): its timer runs the host's own ``sb``.
    """
    from sandbox.remote_runtime.verdict import admitted, strict_requested
    if not strict_requested():
        return None
    from sandbox.core import _remote
    try:
        status = _remote.remote_runtime_status_for_operation(adapter._entry())
    except Exception:  # noqa: BLE001 - remote detail is never forwarded
        status = None
    ok, _ = admitted(status)
    if ok:
        return None
    return _routine_refusal(
        remote, "runtime_revision_mismatch",
        "strict runtime mode requires the remote runtime at this checkout's "
        f"revision; run `sb remote service migrate {remote} --confirm` first",
    )


def _routine_envelope(remote: str | None, *, ok: bool, status: str,
                      data: dict | None = None, code: str | None = None,
                      message: str = "", retryable: bool = False) -> dict:
    return {
        "schema_version": 1,
        "ok": bool(ok),
        "action": "routine",
        "status": status,
        "target": {"kind": "remote", "name": str(remote)} if remote else None,
        "data": data or {},
        "error": None if code is None else {
            "code": code,
            "message": redact(str(message).replace("\r", " ").replace("\n", " "))[:240]
            or code.replace("_", " "),
            "retryable": bool(retryable),
        },
    }


def _routine_refusal(remote, code: str, message: str) -> dict:
    return _routine_envelope(remote, ok=False, status="refused", code=code, message=message)


def _run_routine(args) -> dict:
    """Enable, disable or inspect a remote's cleanup routine, or run it here."""
    from sandbox.resources.cleanup_routine.contract import RoutineError, validate_request
    from sandbox.resources.service import ResourceError

    remote = getattr(args, "remote", None)
    modes = [flag for flag, dest in _ROUTINE_FLAGS[:_ROUTINE_MODES]
             if getattr(args, dest, None) not in (None, False)]
    if len(modes) != 1:
        return _routine_refusal(
            remote, "invalid_mode",
            "choose exactly one of --status, --enable, --disable",
        )
    mode = modes[0]
    foreign = next((flag for flag, present in (
        ("--scope", getattr(args, "scope", None) is not None),
        ("--tier", getattr(args, "tier", None) is not None),
        ("--plan-id", getattr(args, "plan_id", None) is not None),
        ("--detach", bool(getattr(args, "detach", False))),
        ("--scheduled", bool(getattr(args, "scheduled", False))),
        ("--dry-run", bool(getattr(args, "dry_run", False))),
        ("--activate", bool(getattr(args, "activate", False))),
        ("--deactivate", bool(getattr(args, "deactivate", False))),
        ("<name>", getattr(args, "name", None) is not None),
        ("--local", bool(getattr(args, "pin_local", False))),
    ) if present), None)
    enable_only = next((flag for flag, dest in _ROUTINE_FLAGS[_ROUTINE_MODES:]
                        if flag != "--select-file" and getattr(args, dest, None) is not None), None)
    select_only = "--select-file" if getattr(args, "select_file", None) is not None \
        and mode != "--routine-apply-preview" else None
    if foreign or (enable_only and mode != "--enable") or select_only:
        return _routine_refusal(
            remote, "invalid_mode",
            f"{foreign or select_only or enable_only} is not valid for resources routine {mode}",
        )

    if mode in {"--routine-preview", "--routine-apply-preview"}:
        if remote:
            return _routine_refusal(
                remote, "invalid_mode",
                f"{mode} runs on the host itself and takes no --remote",
            )
        return _routine_keepset_operation(args, mode)

    if mode == "--routine-run":
        if remote:
            return _routine_refusal(
                remote, "invalid_mode",
                "--routine-run runs on the host itself and takes no --remote",
            )
        from sandbox.resources.cleanup_routine import run as routine_run

        outcome = routine_run.run_routine()
        error = outcome.get("error") or {}
        record = outcome.get("run") or {}
        return _routine_envelope(
            None, ok=bool(outcome.get("ok")),
            status=str(record.get("outcome") or "refused"),
            data={"run": outcome.get("run")},
            code=error.get("code"), message=error.get("message", ""),
        )

    if not remote:
        return _routine_refusal(None, "remote_required",
                                "--remote is required for resources routine")
    if mode in {"--enable", "--disable"} and not bool(getattr(args, "confirm", False)):
        verb = "enabling" if mode == "--enable" else "disabling"
        return _routine_refusal(
            remote, "protected_operation",
            f"{verb} the cleanup routine is a protected operation; re-run with --confirm",
        )

    adapter = _routine_adapter(remote)
    try:
        adapter._entry()
    except ResourceError as exc:
        return _routine_refusal(remote, "remote_unavailable", str(exc))

    if mode == "--enable":
        refusal = _routine_strict_refusal(remote, adapter)
        if refusal is not None:
            return refusal
    try:
        if mode == "--enable":
            policy = resolve_policy(remote)
            request = validate_request({
                "action": "cleanup_routine_enable",
                "expected_runtime_revision": _routine_revision(),
                "cadence": args.cadence if args.cadence is not None else "daily",
                "timeout": (args.routine_timeout if args.routine_timeout is not None
                            else policy.get("schedule_timeout")),
                "randomized_delay": policy.get("schedule_randomized_delay"),
                "exclusions": list(args.routine_exclude or ()),
            })
        elif mode == "--disable":
            request = {"action": "cleanup_routine_disable"}
        else:
            request = {"action": "cleanup_routine_status", "history": 30}
    except RoutineError as exc:
        return _routine_refusal(remote, exc.code, str(exc))
    except (StorageMonitorConfigError, ValueError, OSError) as exc:
        return _routine_refusal(
            remote, getattr(exc, "code", None) or "policy_resolution_failed", str(exc),
        )

    action = request.pop("action")
    try:
        result = adapter.routine(action, **request)
    except ResourceError as exc:
        return _routine_envelope(
            remote, ok=False, status="failed", code=exc.code, message=str(exc),
            retryable=exc.retryable,
        )
    if result.get("ok") is not True:
        error = result.get("error") if isinstance(result.get("error"), dict) else {}
        return _routine_envelope(
            remote, ok=False, status="refused",
            code=str(error.get("code") or "routine_failed")[:64],
            message=str(error.get("message") or ""),
        )
    data = {key: value for key, value in result.items() if key != "ok"}
    enabled = bool((data.get("routine") or {}).get("enabled"))
    return _routine_envelope(remote, ok=True,
                             status="enabled" if enabled else "disabled", data=data)


def _routine_keepset_operation(args, mode: str) -> dict:
    """Spec 090: host-local keep-set preview or one-time approved apply."""
    from sandbox.core._config import load_config
    from sandbox.resources.context import reclaim_service
    from sandbox.resources.keepset import routine as keepset

    env = keepset.HostEnv.from_host()
    try:
        host_config = load_config()
        if mode == "--routine-preview":
            data = keepset.preview(reclaim_service(None), env, host_config=host_config)
            if data.get("plan_id") is None:
                # Missing safety evidence: a report with nothing to approve.
                return _routine_envelope(
                    None, ok=False, status="incomplete", data={"preview": data},
                    code="safety_evidence_missing",
                    message="safety evidence missing: " + ", ".join(data.get("missing") or ()))
            return _routine_envelope(None, ok=True, status="previewed", data={"preview": data})
        if not getattr(args, "confirm", False):
            return _routine_refusal(
                None, "confirmation_required",
                "a one-time cleanup removes data; re-run with --confirm")
        if not getattr(args, "select_file", None):
            return _routine_refusal(None, "invalid_mode",
                                    "--routine-apply-preview needs --select-file")
        try:
            approved = keepset.read_selection(args.select_file)
        except (OSError, ValueError, UnicodeDecodeError) as exc:
            return _routine_refusal(None, "invalid_selection", str(exc))
        report = keepset.apply_approved(
            reclaim_service(None), env, host_config=host_config,
            plan_id=str(args.routine_apply_preview), approved=approved)
        ok = report.get("stopped") is None
        return _routine_envelope(None, ok=ok, status="applied" if ok else "partial",
                                 data={"one_time": report},
                                 code=None if ok else "safety_evidence_lost",
                                 message="" if ok else str(report.get("stopped")))
    except keepset.OperationRefused as exc:
        return _routine_refusal(None, exc.code, str(exc))


def _run_pins(args) -> dict:
    """Spec 090 FR-014: pin, unpin or list this host's pins."""
    from sandbox.resources.keepset import evidence as keepset_evidence
    from sandbox.resources.keepset.routine import HostEnv
    from sandbox.resources.service import ResourceError, result

    action = args.action
    if getattr(args, "remote", None):
        return result(False, action, status="refused", error=ResourceError(
            "pins live on the host that runs the routine; run this there", "invalid_mode"))
    name = getattr(args, "name", None)
    if action in {"pin", "unpin"} and not keepset_evidence.valid_pin_name(name):
        return result(False, action, status="refused", error=ResourceError(
            "a pin needs one item name (letters, digits and ._:@/+=-)", "invalid_pin_name"))
    if action == "pins" and name is not None:
        return result(False, action, status="refused", error=ResourceError(
            "resources pins takes no name", "invalid_mode"))
    root = HostEnv.from_host().store_root
    pins, readable = keepset_evidence.read_pins(root)
    if not readable:
        return result(False, action, status="refused", error=ResourceError(
            "the pin file is unreadable or unsafe; fix or remove it", "pins_unreadable"))
    if action == "pin":
        pins[name] = {"pinned_at": utc_iso_now()}
        keepset_evidence.write_pins(root, pins)
    elif action == "unpin":
        if name not in pins:
            return result(False, action, status="refused", error=ResourceError(
                f"{name} is not pinned", "pin_not_found"))
        pins.pop(name)
        keepset_evidence.write_pins(root, pins)
    return result(True, action, status="ok", data={"pins": dict(sorted(pins.items()))})


def utc_iso_now() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _emit_routine(payload: dict, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, sort_keys=True))
        return
    target = (payload.get("target") or {}).get("name", "this host")
    print(f"resources routine: {payload.get('status')} ({target})")
    error = payload.get("error") or {}
    if error:
        print(f"  {error.get('code')}: {error.get('message')}")
    data = payload.get("data") or {}
    run = data.get("run")
    if isinstance(run, dict):
        _emit_routine_run(run)
    preview = data.get("preview")
    if isinstance(preview, dict):
        _emit_keepset_summary(preview.get("summary") or {})
        print(f"  preview {preview.get('plan_id')}: {preview.get('item_count')} removable items"
              f" ({preview.get('preview_path')})")
    one_time = data.get("one_time")
    if isinstance(one_time, dict):
        print(f"  one-time {one_time.get('run_id')}: removed {one_time.get('removed')},"
              f" reclaimed {_human_bytes(one_time.get('bytes_reclaimed'))},"
              f" manifest {one_time.get('manifest')}")
        skipped = one_time.get("skipped_reasons") or {}
        if skipped:
            print("    skipped: " + ", ".join(f"{k}={v}" for k, v in sorted(skipped.items())))
    routine = data.get("routine")
    if not isinstance(routine, dict):
        return
    print(f"  cadence {routine.get('cadence') or '-'}"
          f"  timeout {routine.get('timeout') or '-'}"
          f"  jitter {routine.get('randomized_delay') or '-'}")
    effective = routine.get("effective_exclusions") or []
    print(f"  exclusions: {', '.join(effective) if effective else 'none'}")
    if routine.get("enabled"):
        print(f"  next run: {routine.get('next_run') or 'unknown'}")
    print(f"  enabled revision: {routine.get('enabled_revision') or '-'}"
          f"  last run revision: {data.get('last_run_revision') or '-'}")
    runs = data.get("runs") or []
    if not runs:
        print("  no runs recorded")
    for item in runs:
        if isinstance(item, dict):
            _emit_routine_run(item)


def _emit_keepset_summary(block: dict) -> None:
    evidence = block.get("evidence") or {}
    if evidence and not evidence.get("complete"):
        print("  safety evidence missing: " + ", ".join(evidence.get("missing") or ()))
    checkouts = block.get("checkouts") or {}
    host = block.get("host_items") or {}
    print(f"  checkouts: {checkouts.get('candidates', 0)} removable"
          f" ({_human_bytes(checkouts.get('candidate_bytes'))});"
          f" host items: {host.get('candidates', 0)} removable"
          f" ({_human_bytes(host.get('candidate_bytes'))})")
    cache = block.get("build_cache") or {}
    if cache:
        print(f"  build cache: total {_human_bytes(cache.get('total_bytes'))},"
              f" cap {_human_bytes(cache.get('cap_bytes'))},"
              f" trim {_human_bytes(cache.get('planned_trim_bytes'))} ({cache.get('reason')})")
    unknown = block.get("unknown") or {}
    if unknown.get("count"):
        print(f"  unknown ownership (kept): {unknown.get('count')} items,"
              f" {_human_bytes(unknown.get('bytes'))}")
    attribution = block.get("attribution") or {}
    if attribution.get("used_bytes") is not None:
        print(f"  used {_human_bytes(attribution.get('used_bytes'))}:"
              f" attributed {_human_bytes(attribution.get('attributed_bytes'))},"
              f" unknown {_human_bytes(attribution.get('unknown_ownership_bytes'))},"
              f" unexplained {_human_bytes(attribution.get('unexplained_bytes'))}")


def _emit_routine_run(run: dict) -> None:
    reason = f" ({run.get('reason')})" if run.get("reason") else ""
    print(f"  run {run.get('run_id')} {run.get('started_at') or '-'}:"
          f" {run.get('outcome')}{reason}"
          f" reclaimed {_human_bytes(run.get('bytes_reclaimed'))},"
          f" removed {run.get('removed', 0)}, skipped {run.get('skipped', 0)}")
    reasons = run.get("skipped_reasons") or {}
    if isinstance(reasons, dict) and reasons:
        print("    skipped: " + ", ".join(
            f"{key}={value}" for key, value in sorted(reasons.items())))
    if run.get("manifest"):
        print(f"    manifest: {run.get('manifest')}")
    if isinstance(run.get("keep_set"), dict):
        _emit_keepset_summary(run["keep_set"])


def _human_bytes(value) -> str:
    if not isinstance(value, int):
        return "unknown"
    units = ("B", "KiB", "MiB", "GiB", "TiB")
    amount = float(value)
    for unit in units:
        if abs(amount) < 1024 or unit == units[-1]:
            return f"{amount:.1f} {unit}"
        amount /= 1024
    return f"{value} B"


def _monitor_percent(value, *, fallback_bytes=None, total_bytes=None) -> str:
    if (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
        and 0 <= float(value) <= 1
    ):
        return f"{float(value) * 100:.1f}%"
    if (
        isinstance(fallback_bytes, int)
        and isinstance(total_bytes, int)
        and not isinstance(fallback_bytes, bool)
        and not isinstance(total_bytes, bool)
        and total_bytes > 0
    ):
        return f"{fallback_bytes * 100.0 / total_bytes:.1f}%"
    return "unknown"


def _monitor_next_command(target: dict, level: str, threshold: str | None) -> str:
    """Return the review command for warning/critical output."""
    remote = target.get("name") if target.get("kind") == "remote" else None
    suffix = f" --remote {remote}" if remote else ""
    if level == "critical" or threshold == "critical_ratio":
        return f"sb resources cleanup --tier safe --confirm{suffix}"
    return f"sb resources plan --tier safe{suffix}"


def _emit_monitor(payload: dict, as_json: bool) -> None:
    """Render a monitor record without hiding capacity evidence behind errors."""
    payload = redact(payload)
    if as_json:
        # Keep the standard envelope and the complete MonitorRunRecord intact.
        print(json.dumps(payload, sort_keys=True))
        return

    target = payload.get("target") or {}
    target_name = target.get("name", "unresolved")
    print(f"resources monitor: {payload.get('status', 'unknown')} ({target_name})")
    if target:
        print(
            f"  target kind={target.get('kind', 'unknown')}; "
            f"name={target_name}"
        )

    data = payload.get("data")
    if not isinstance(data, dict):
        data = {}
    level = str(data.get("level") or payload.get("status") or "unknown")
    free_bytes = data.get("free_bytes")
    total_bytes = data.get("total_bytes")
    free_ratio = data.get("free_ratio")
    free_percent = _monitor_percent(
        free_ratio, fallback_bytes=free_bytes, total_bytes=total_bytes,
    )
    warn_ratio = data.get("warn_ratio")
    critical_ratio = data.get("critical_ratio")
    threshold = data.get("threshold_crossed")

    if data:
        if level in {"warning", "critical"}:
            threshold_ratio = data.get(threshold) if isinstance(threshold, str) else None
            print(
                f"  CAPACITY {level.upper()}: {_human_bytes(free_bytes)} free of "
                f"{_human_bytes(total_bytes)} ({free_percent}); threshold "
                f"{threshold or 'unknown'} ({_monitor_percent(threshold_ratio)})"
            )
            guidance = data.get("guidance")
            if isinstance(guidance, str) and guidance:
                print(f"    {guidance}")
            print(
                f"    next: `{_monitor_next_command(target, level, threshold)}`"
            )
        elif level == "unknown":
            print(
                f"  CAPACITY UNKNOWN: {_human_bytes(free_bytes)} free of "
                f"{_human_bytes(total_bytes)} ({free_percent}); thresholds warn "
                f"{_monitor_percent(warn_ratio)} / critical "
                f"{_monitor_percent(critical_ratio)}"
            )
            guidance = data.get("guidance")
            if isinstance(guidance, str) and guidance:
                print(f"    {guidance}")
        else:
            # Normal output intentionally contains no warning line.
            print(
                f"  {_human_bytes(free_bytes)} free of {_human_bytes(total_bytes)} "
                f"({free_percent}); thresholds warn {_monitor_percent(warn_ratio)} "
                f"/ critical {_monitor_percent(critical_ratio)}"
            )

        auto = data.get("auto")
        if isinstance(auto, dict):
            state = "enabled" if auto.get("enabled") else "disabled"
            details = [
                f"eligible={auto.get('eligible', False)}",
                f"tier={auto.get('tier') or 'none'}",
                f"ran={auto.get('ran', False)}",
                f"reclaimed {_human_bytes(auto.get('reclaimed_bytes'))}",
            ]
            if auto.get("reason"):
                details.append(f"reason={auto['reason']}")
            print(f"  automatic reclamation: {state}; " + "; ".join(details))

        reap = data.get("reap")
        if isinstance(reap, dict):
            candidates = reap.get("candidates", 0)
            if reap.get("dry_run"):
                print(
                    f"  reap: dry run — {candidates} candidates, "
                    f"{_human_bytes(reap.get('reclaimed_bytes'))} would be reclaimed"
                )
            else:
                print(
                    f"  reap: enabled — {candidates} candidates, "
                    f"{_human_bytes(reap.get('reclaimed_bytes'))} reclaimed"
                )

        try:
            record_target = {
                "kind": target.get("kind"), "name": target.get("name"),
            }
            if record_target["kind"] and record_target["name"]:
                print(f"  record: {record_path(record_target)}")
        except (TypeError, ValueError, OSError):
            # A refusal or malformed test seam has no record path to report.
            pass

    errors = data.get("errors")
    if isinstance(errors, list) and errors:
        print("  errors:")
        for error in errors:
            if isinstance(error, dict):
                print(
                    f"    {error.get('code', 'monitor_error')}: "
                    f"{error.get('message', 'monitor failed')}"
                )
    top_error = payload.get("error")
    if isinstance(top_error, dict):
        # Run records can carry the same error in ``data.errors``.  Avoid
        # printing a duplicate while still preserving refusal evidence.
        top_pair = (top_error.get("code"), top_error.get("message"))
        data_pairs = {
            (item.get("code"), item.get("message"))
            for item in errors or () if isinstance(item, dict)
        }
        if top_pair not in data_pairs:
            print(
                f"  {top_error.get('code', 'monitor_error')}: "
                f"{top_error.get('message', 'monitor failed')}"
            )


def _emit_schedule(payload: dict, as_json: bool) -> None:
    """Render a schedule plan or lifecycle result without hiding paths."""
    if as_json:
        print(json.dumps(payload, sort_keys=True))
        return
    target = payload.get("target") or {}
    name = target.get("name", "unresolved")
    print(f"resources schedule: {payload.get('status', 'unknown')} ({name})")
    error = payload.get("error")
    if isinstance(error, dict):
        print(f"  {error.get('code', 'schedule_failed')}: {error.get('message', 'schedule failed')}")
    data = payload.get("data")
    if not isinstance(data, dict):
        return
    if "enabled" in data:
        print(f"  enabled: {str(bool(data.get('enabled'))).lower()}")
    if data.get("platform"):
        print(f"  platform: {data['platform']}")
    if data.get("calendar"):
        cadence = f"{data['calendar']}"
        if data.get("randomized_delay"):
            cadence += f" (randomized delay {data['randomized_delay']}"
            if data.get("timeout") and data.get("timeout_enforced") is not False:
                cadence += f", timeout {data['timeout']}"
            cadence += ")"
        print(f"  cadence: {cadence}")
    if data.get("timeout_enforced") is False:
        print("  timeout: unenforceable on this platform; activation refused")
    command = data.get("command")
    if isinstance(command, list):
        print(f"  command: {shlex.join(str(item) for item in command)}")
    paths = data.get("paths")
    if isinstance(paths, dict):
        for key, value in paths.items():
            if isinstance(value, str):
                label = "would write" if payload.get("status") == "planned" else key
                print(f"  {label}: {value}")
    for value in data.get("legacy_installed") or ():
        remote = f" --remote {shlex.quote(name)}" if target.get("kind") == "remote" else ""
        print(f"  legacy unit: {value} (remove: sb resources schedule{remote} --deactivate --confirm)")
    for label, key in (("activate", "activate_command"), ("deactivate", "deactivate_command")):
        if label == "activate" and data.get("activation_supported") is False:
            print("  activate: unsupported on this platform")
            continue
        value = data.get(key)
        if isinstance(value, list):
            print(f"  {label}: {shlex.join(str(item) for item in value)}")
    for label, key in (("written", "paths_written"), ("removed", "paths_removed")):
        values = data.get(key)
        if isinstance(values, list):
            for value in values:
                print(f"  path {label}: {value}")
    units = data.get("units")
    if isinstance(units, dict) and payload.get("status") == "planned":
        print("  units:")
        for name, content in units.items():
            print(f"    {name}:")
            if isinstance(content, str):
                for line in content.splitlines():
                    print(f"      {line}")


def _emit(payload: dict, as_json: bool) -> None:
    payload = redact(payload)
    if payload.get("action") == "monitor":
        _emit_monitor(payload, as_json)
        return
    if payload.get("action") == "schedule":
        _emit_schedule(payload, as_json)
        return
    if as_json:
        print(json.dumps(payload, sort_keys=True))
        return
    target = payload.get("target") or {}
    print(
        f"resources {payload.get('action')}: {payload.get('status')} "
        f"({target.get('name', 'unresolved')})"
    )
    if target:
        print(
            f"  target kind={target.get('kind', 'unknown')}; "
            f"name={target.get('name', 'unresolved')}"
        )
    if payload.get("error"):
        error = payload["error"]
        print(f"  {error.get('code')}: {error.get('message')}")
        return
    if payload.get("status") == "accepted" and payload.get("kind") == "resource-scan":
        probe = payload.get("probe") or {}
        poll = payload.get("poll") or {}
        print(
            f"  detached scan accepted: job {payload.get('job_id', 'unknown')} "
            f"(budget {probe.get('budget_seconds', 'unknown')}s; "
            f"worker {probe.get('worker_mode', 'unknown')})"
        )
        if poll.get("status"):
            print(f"  status: {poll['status']}")
        if poll.get("output"):
            print(f"  output: {poll['output']}")
        return
    data = payload.get("data") or {}
    if payload.get("action") == "status":
        capacity = data.get("capacity") or {}
        summary = data.get("summary") or {}
        print(
            f"  used {_human_bytes(capacity.get('used_bytes'))} / "
            f"{_human_bytes(capacity.get('total_bytes'))}; "
            f"available {_human_bytes(capacity.get('available_bytes'))}"
        )
        if data.get("storage_groups"):
            _emit_storage_groups(data["storage_groups"], target.get("name"))
        else:
            _emit_unattributed(capacity, summary)
        print(
            f"  reclaimable {_human_bytes(summary.get('reclaimable_bytes'))}; "
            f"unknown {_human_bytes(summary.get('unknown_bytes'))}"
        )
        _emit_directory_index(data.get("deep_attribution") or {})
        pressure = data.get("capacity_pressure") or {}
        if pressure:
            recovery = pressure.get("recovery") or {}
            print(
                "  network capacity pressure: "
                f"{pressure.get('level', 'unknown')} "
                f"({pressure.get('managed_user_defined_network_count', 'unknown')} "
                "managed user-defined networks; "
                f"threshold {pressure.get('threshold', 'unknown')}; "
                f"confidence {pressure.get('confidence', 'unknown')})"
            )
            if recovery.get("code") or recovery.get("guidance"):
                print(
                    f"  network recovery ({recovery.get('code') or 'monitoring'}): "
                    f"{recovery.get('guidance', 'none')}"
                )
        for item in (summary.get("owners") or ())[:5]:
            print(
                f"  owner {_human_bytes(item.get('measured_bytes')):>12} "
                f"{item.get('id')}"
            )
        for item in (summary.get("categories") or ())[:5]:
            print(
                f"  class {_human_bytes(item.get('measured_bytes')):>12} "
                f"{item.get('id')}"
            )
        for item in (data.get("resources") or ())[:20]:
            print(
                f"  {_human_bytes(item.get('size_bytes')):>12} "
                f"{item.get('classification', 'unknown'):>16} "
                f"{item.get('display_name', item.get('resource_id'))}"
            )
        for category in data.get("category_outcomes") or ():
            if category.get("status") not in {"complete", "observed"}:
                measured = category.get("measured_bytes")
                skipped = category.get("unmeasured_count")
                detail = (
                    ""
                    if measured is None and skipped is None
                    else (
                        f"; measured {_human_bytes(measured)}"
                        f"; unmeasured rows {skipped}"
                    )
                )
                print(
                    f"  partial: {category.get('category')} "
                    f"({category.get('status')}"
                    f"{': ' + str(category['reason']) if category.get('reason') else ''}"
                    f"){detail}"
                )
        _emit_reclaim(data)
        _emit_deep(data.get("deep_attribution") or {})
    elif payload.get("action") in {"plan", "reap"} and data.get("tier"):
        _emit_reclaim_plan(data)
    elif payload.get("action") in {"cleanup", "reap"} and data.get("tier"):
        _emit_reclaim_cleanup(data)
    elif payload.get("action") == "plan":
        print(f"  plan: {data.get('plan_id')}")
        print(f"  expires: {data.get('expires_at')}")
        print(
            f"  candidates: {len(data.get('candidates') or ())}; "
            f"estimated {_human_bytes(data.get('estimated_reclaimable_bytes'))}"
        )
    else:
        print(
            f"  outcomes: {len(data.get('outcomes') or ())}; "
            f"observed reclaimed "
            f"{_human_bytes(data.get('observed_reclaimed_bytes'))}"
        )


def _emit_storage_groups(report: dict, remote: str | None) -> None:
    """What fills the disk, one line per group, then what no group explains."""
    age = report.get("index_age_seconds")
    target = f" --remote {remote}" if remote else ""
    scan = f"sb resources status{target} --deep --refresh --budget 1800 --detach"
    if age is None:
        print(f"  no saved scan of this disk yet; start one: {scan}")
    else:
        partial = "" if report.get("index_complete") else " (partial coverage)"
        origin = "this scan" if report.get("index_source") == "scan" else f"the scan saved {age / 3600:.1f} h ago"
        print(f"  what uses the space, from {origin}{partial}:")
    if report.get("index_consistent") is False:
        print("  some directory sizes disagree with their parent; showing the parent totals")
    for item in report.get("groups") or ():
        measured = item.get("bytes")
        size = "not measured" if measured is None else _human_bytes(measured)
        live = "  (measured now)" if item.get("source") == "live" and measured is not None else ""
        print(f"  {size:>14}  {item.get('label')}{live}")
    if overage := report.get("overage_bytes"):
        print(f"  {_human_bytes(overage):>14}  measured groups exceed current disk usage")
        print(f"    Refresh the scan to compare measurements taken closer together: {scan}")
    else:
        print(f"  {_human_bytes(report.get('unexplained_bytes')):>14}  unexplained")
    if age is not None and not overage:
        print("    look at: data written since that scan, and deleted files a process still "
              f"holds open (--deep lists them). New scan: {scan}")


def _emit_unattributed(capacity: dict, summary: dict) -> None:
    """Lead with the gap: unattributed space is the finding, not a footnote."""
    used = capacity.get("used_bytes")
    unknown = summary.get("unknown_bytes")
    if not isinstance(unknown, int) or not isinstance(used, int) or used <= 0:
        return
    share = unknown * 100.0 / used
    marker = "UNATTRIBUTED" if share >= 10 else "unattributed"
    print(
        f"  {marker}: {_human_bytes(unknown)} of {_human_bytes(used)} used "
        f"({share:.1f}%) is not attributed to any measured resource"
    )
    if share >= 10:
        print(
            "  attribution is incomplete — rerun with --deep, or rebuild the "
            "host directory index with --refresh"
        )


def _emit_directory_index(deep: dict) -> None:
    index = deep.get("directory_index") if isinstance(deep, dict) else None
    if not isinstance(index, dict):
        return
    age = index.get("age_seconds")
    print(
        f"  directory index: {index.get('source', 'unknown')}; "
        f"complete={index.get('complete')}; stale={index.get('stale')}; "
        f"age={'unknown' if age is None else str(int(age)) + 's'}; "
        f"depth={index.get('depth', 'unknown')}; "
        f"floor {_human_bytes(index.get('minimum_row_bytes'))}"
    )
    if index.get("source") == "cache_missing":
        print(
            "  no cached host directory index — run "
            "`sb resources status --deep --refresh` to build one"
        )


def _emit_deep(deep: dict) -> None:
    """Render the complete public deep-attribution contract without identifiers."""
    if not deep:
        return
    reconciliation = deep.get("reconciliation") or {}
    print(f"  deep status: {deep.get('status', 'unknown')}")
    for filesystem in deep.get("filesystems") or ():
        print(
            f"  filesystem {filesystem.get('display_name', 'unknown')} "
            f"({filesystem.get('filesystem_type', 'unknown')}): "
            f"used {_human_bytes(filesystem.get('used_bytes'))} / "
            f"{_human_bytes(filesystem.get('total_bytes'))}; "
            f"available {_human_bytes(filesystem.get('available_bytes'))}; "
            f"observed {_human_bytes(filesystem.get('observed_allocated_bytes'))}"
        )
        print(
            f"    writable={filesystem.get('writable')}; "
            f"selected={filesystem.get('selected')} "
            f"({filesystem.get('selection_reason', 'unknown')}); "
            f"status={filesystem.get('status', 'unknown')}; hardlinks="
            f"{filesystem.get('hardlink_deduplication', 'unknown')}"
        )
        print(
            f"    mount_id={filesystem.get('mount_id') or 'none'}; "
            f"parent_mount_id={filesystem.get('parent_mount_id') or 'none'}; "
            f"capacity_scope_id={filesystem.get('capacity_scope_id') or 'none'}; "
            f"mount_flags={','.join(map(str, filesystem.get('mount_flags') or ())) or 'none'}"
        )
        limitations = filesystem.get("limitations") or ()
        if limitations:
            print(f"    limitations: {', '.join(map(str, limitations))}")
    print(
        f"  deep used {_human_bytes(reconciliation.get('used_bytes'))}; "
        f"accounted {_human_bytes(reconciliation.get('accounted_bytes'))}; "
        f"residual {_human_bytes(reconciliation.get('residual_unexplained_bytes'))}; "
        f"deleted-open {_human_bytes(reconciliation.get('deleted_open_bytes'))}; "
        f"directory allocated {_human_bytes(reconciliation.get('directory_allocated_bytes'))}; "
        f"overhead {_human_bytes(reconciliation.get('observable_overhead_bytes'))}; "
        f"logical overlap {_human_bytes(reconciliation.get('overlapping_logical_bytes'))}; "
        f"overage {_human_bytes(reconciliation.get('overage_bytes'))}; "
        f"drift {_human_bytes(reconciliation.get('drift_bytes'))} "
        f"(material={reconciliation.get('drift_material')}); capacity drift "
        f"{_human_bytes(reconciliation.get('capacity_drift_bytes'))} "
        f"(material={reconciliation.get('capacity_drift_material')}); "
        f"attributed drift "
        f"{_human_bytes(reconciliation.get('attributed_drift_bytes'))} "
        f"(material={reconciliation.get('attributed_drift_material')})"
    )
    for capability in deep.get("capabilities") or ():
        print(
            f"  tool {capability.get('category')}: {capability.get('name')} "
            f"({capability.get('status')}); version="
            f"{capability.get('version') or 'unknown'}; fallback="
            f"{capability.get('fallback')}; privilege="
            f"{capability.get('privilege', 'unknown')}"
        )
        limitations = capability.get("limitations") or ()
        if limitations:
            print(f"    limitations: {', '.join(map(str, limitations))}")
    filesystem_labels = {
        item.get("filesystem_id"): item.get("display_name", "unknown filesystem")
        for item in deep.get("filesystems") or ()
    }
    for coverage in deep.get("coverage") or ():
        reason = coverage.get("reason") or "none"
        boundary = coverage.get("boundary_id")
        boundary_label = filesystem_labels.get(boundary, "host-wide")
        print(
            f"  coverage: {coverage.get('category')} "
            f"({coverage.get('status')}: {reason}); duration="
            f"{coverage.get('duration_ms', 'unknown')}ms; confidence="
            f"{coverage.get('confidence', 'unknown')}; privilege_sufficient="
            f"{coverage.get('privilege_sufficient')}; boundary={boundary_label}"
        )
        if coverage.get("status") not in {"complete", "not_selected"}:
            print(
                f"  deep partial: {coverage.get('category')} "
                f"({coverage.get('status')}: {reason})"
            )
    findings_by_filesystem: dict[str | None, list[dict]] = {}
    for finding in deep.get("findings") or ():
        findings_by_filesystem.setdefault(finding.get("filesystem_id"), []).append(finding)
    ranking_groups = [
        (filesystem_id, findings_by_filesystem.get(filesystem_id, ()))
        for filesystem_id in filesystem_labels
    ]
    ranking_groups.extend(
        (filesystem_id, findings)
        for filesystem_id, findings in findings_by_filesystem.items()
        if filesystem_id not in filesystem_labels
    )
    for filesystem_id, findings in ranking_groups:
        print(f"  rankings for {filesystem_labels.get(filesystem_id, 'unassigned diagnostics')}")
        for finding in sorted(
            findings,
            key=lambda item: (
                int(item.get("observed_bytes") or 0),
                str(item.get("finding_id") or ""),
            ),
            reverse=True,
        )[:100]:
            print(
                f"    {_human_bytes(finding.get('observed_bytes')):>12} "
                f"{finding.get('kind', 'unknown'):>16} "
                f"{finding.get('display_name', 'unknown')} "
                f"[{finding.get('guidance', 'monitoring_only')}] "
                f"accounted={finding.get('capacity_accounted')}; "
                f"overlap={finding.get('overlap', 'unknown')}; "
                f"activity={finding.get('activity', 'unknown')}; "
                f"owner={((finding.get('owner') or {}).get('kind') or 'none')}:"
                f"{((finding.get('owner') or {}).get('id') or 'none')}; "
                f"unique={_human_bytes(finding.get('unique_bytes'))}; "
                f"shared={_human_bytes(finding.get('shared_bytes'))}; "
                f"potentially reclaimable="
                f"{_human_bytes(finding.get('potentially_reclaimable_bytes'))}; "
                f"evidence={','.join(map(str, finding.get('evidence') or ())) or 'none'}; "
                f"limitations={','.join(map(str, finding.get('limitations') or ())) or 'none'}"
            )


def _emit_reclaim(data: dict) -> None:
    """Lead with the classification: it is the answer, not an appendix."""
    block = data.get("reclaim")
    if not isinstance(block, dict):
        return
    print(
        f"  reclaim inventory: {block.get('status', 'unknown')}"
        f"{' (' + str(block['reason']) + ')' if block.get('reason') else ''}; "
        f"root {block.get('deployment_root', 'unknown')}"
    )
    for row in block.get("classes") or ():
        print(
            f"    {row.get('class', 'UNKNOWN'):>9} "
            f"{row.get('count', 0):>4} entries "
            f"{_human_bytes(row.get('bytes')):>12}"
            + (
                f"  ({row.get('unmeasured')} unmeasured)"
                if row.get("unmeasured") else ""
            )
        )
    volumes = block.get("volumes") or {}
    print(
        f"    volumes: {volumes.get('eligible', 0)} workspace-scoped eligible "
        f"({_human_bytes(volumes.get('eligible_bytes'))}); "
        f"{volumes.get('protected', 0)} protected"
    )
    tiers = block.get("tiers") or {}
    if tiers:
        print(
            "    tier totals: " + " | ".join(
                f"{name} {tiers[name]['candidates']} "
                f"({_human_bytes(tiers[name]['bytes'])})"
                for name in ("safe", "tmp", "all") if name in tiers
            )
        )
    drift = block.get("drift") or {}
    print(
        f"    index drift: {drift.get('indexed_absent', 0)} indexed but absent; "
        f"{drift.get('present_unindexed', 0)} present but unindexed"
    )
    if block.get("truncated") or block.get("unmeasured_count"):
        print(
            f"    PARTIAL: {block.get('unmeasured_count', 0)} entries unmeasured"
            f"{'; entry walk truncated' if block.get('truncated') else ''}"
        )
    pressure = block.get("capacity_pressure") or {}
    if pressure.get("level") in {"warning", "critical"}:
        print(
            f"    CAPACITY {str(pressure.get('level')).upper()}: "
            f"{_human_bytes(pressure.get('free_bytes'))} free "
            f"({(pressure.get('free_ratio') or 0) * 100:.1f}%); threshold "
            f"{pressure.get('threshold_crossed')} — {pressure.get('guidance')}"
        )


def _emit_reclaim_plan(data: dict) -> None:
    print(f"  plan: {data.get('plan_id')}  tier: {data.get('tier')}")
    print(f"  expires: {data.get('expires_at')}")
    print(
        f"  candidates: {len(data.get('candidates') or ())}; "
        f"estimated {_human_bytes(data.get('estimated_reclaimable_bytes'))}"
    )
    for item in (data.get("candidates") or ())[:200]:
        print(
            f"    {_human_bytes(item.get('bytes')):>12} "
            f"{item.get('kind', 'unknown'):>9} "
            f"{item.get('class', 'unknown'):>8} "
            f"{item.get('display_name', item.get('locator'))} "
            f"[{item.get('reason')}] mtime={item.get('modified_at') or 'unknown'}"
        )
    skipped = data.get("skipped") or ()
    print(f"  skipped: {len(skipped)}")
    for item in skipped[:200]:
        print(
            f"    {item.get('kind', 'unknown'):>9} "
            f"{item.get('display_name', item.get('locator'))} "
            f"[{item.get('reason')}]"
        )
        for command in ((item.get("remedy") or {}).get("commands") or ())[:8]:
            print(f"      {command}")
    totals = data.get("tier_totals") or {}
    if totals:
        print(
            "  tier totals: " + " | ".join(
                f"{name} {_human_bytes(totals[name])}"
                for name in ("safe", "tmp", "all") if name in totals
            )
        )
    if data.get("truncated") or data.get("unmeasured_count"):
        print(
            f"  PARTIAL inventory: {data.get('unmeasured_count', 0)} entries "
            f"unmeasured{'; walk truncated' if data.get('truncated') else ''} — "
            "candidates below are what could be measured, not the whole host"
        )


def _emit_reclaim_cleanup(data: dict) -> None:
    print(f"  tier: {data.get('tier')}  run: {data.get('run_id')}")
    print(f"  manifest: {data.get('manifest_path')}")
    print(
        f"  processed {data.get('processed_candidates')} of "
        f"{data.get('planned_candidates')} candidates; reclaimed "
        f"{_human_bytes(data.get('observed_reclaimed_bytes'))}"
        + ("; RESUMED" if data.get("resumed") else "")
    )
    counts: dict[str, int] = {}
    for item in data.get("outcomes") or ():
        counts[item.get("status", "unknown")] = counts.get(
            item.get("status", "unknown"), 0,
        ) + 1
    print("  outcomes: " + ", ".join(
        f"{name}={value}" for name, value in sorted(counts.items())
    ) or "  outcomes: none")
    for item in data.get("outcomes") or ():
        if item.get("status") not in {"removed", "already_absent"}:
            print(
                f"    {item.get('status')}: {item.get('resource_id')} "
                f"[{item.get('reason')}]"
            )
    reconciled = data.get("reconciled") or {}
    if reconciled:
        print(
            f"  reconciled: registry {reconciled.get('registry_removed', 0)}; "
            f"index {reconciled.get('index_removed', 0)} "
            f"(pending {reconciled.get('index_pending', 0)}); "
            f"leases {reconciled.get('leases_removed', 0)}"
            + (
                f"; {reconciled.get('status')}"
                f" ({reconciled.get('reason')})"
                if reconciled.get("status") != "complete" else ""
            )
        )
    if data.get("budget_exhausted"):
        print(
            "  BUDGET EXHAUSTED: not every candidate was processed — re-run the "
            "same tier to continue"
        )


# Actions served by the remote host-memory protocol, which caps a budget at
# 300 seconds (sandbox/resources/host_memory/remote.py).
_HOST_MEMORY_ACTIONS = frozenset({
    "swap-status", "swap-plan", "swap-apply", "swap-disable", "swap-history",
})
_MAX_HOST_MEMORY_BUDGET = 300


def _invalid_budget(args) -> dict | None:
    """Refuse an out-of-range ``--budget`` before any service or remote call.

    The resource services and the remote probe reject the same values later,
    but a remote rejection reaches the caller as a transport failure.
    """
    from sandbox.resources.detached import _MAX_PROBE_BUDGET

    budget = getattr(args, "budget", None)
    if budget is None:
        return None
    action = args.action
    host_memory = action in _HOST_MEMORY_ACTIONS
    limit = _MAX_HOST_MEMORY_BUDGET if host_memory else _MAX_PROBE_BUDGET
    if math.isfinite(budget) and 0 < budget <= limit:
        return None
    message = (f"--budget must be more than 0 and at most {limit} seconds "
               f"(got {budget:g})")
    remote = getattr(args, "remote", None)
    from sandbox.resources.service import ResourceError, result
    error = ResourceError(message, "invalid_budget")
    if action == "monitor":
        return _monitor_refusal(remote, error, "invalid_budget")
    if host_memory:
        return {"schema_version": 1, "ok": False, "action": action,
                "status": "refused",
                "target": {"kind": "remote", "name": remote} if remote else None,
                "data": {},
                "error": {"code": "invalid_budget", "message": message,
                          "retryable": False}}
    return result(False, action, status="refused", error=error)


def _tier_action(args) -> bool:
    return bool(getattr(args, "tier", None)) and args.action in {"plan", "cleanup"}


def _host_memory_cli(args):
    """Run the completed remote-only host-memory status action."""
    action = args.action
    remote = getattr(args, "remote", None)
    target = {"kind": "remote", "name": remote} if remote else None
    if not remote:
        return {
            "schema_version": 1, "ok": False, "action": action,
            "status": "refused", "target": target, "data": {},
            "error": {"code": "remote_required",
                      "message": "--remote is required for host-memory operations",
                      "retryable": False},
        }
    if (getattr(args,"plan_id",None) or bool(getattr(args,"confirm",False))
            or any(getattr(args, name, None) for name in
                      ("scope", "tier", "node_store_family", "detach", "request_id"))):
        return {"schema_version": 1, "ok": False, "action": action,
                "status": "refused", "target": target, "data": {},
                "error": {"code": "invalid_mode", "message": "option is not valid for this host-memory action", "retryable": False}}
    budget = 15 if args.budget is None else args.budget
    try:
        return host_memory_status(remote,budget_seconds=budget)
    except Exception as exc:
        code = getattr(exc, "code", None) or str(exc)
        if code not in {"unknown_remote", "remote_runtime_revision_mismatch",
                        "remote_service_ownership_unknown"}:
            code = "unknown_remote"
        return {"schema_version": 1, "ok": False, "action": action,
                "status": "refused", "target": target, "data": {},
                "error": {"code": code, "message": str(exc)[:240], "retryable": False}}


def _swap_plan_cli(args):
    """Render one deterministic controller-owned enable plan without mutation."""
    action = args.action
    remote = getattr(args, "remote", None)
    if not remote:
        return {
            "schema_version": 1, "ok": False, "action": action,
            "status": "refused", "target": None, "data": {},
            "error": {"code": "remote_required",
                      "message": "--remote is required for host-memory operations",
                      "retryable": False},
        }
    if any(getattr(args, name, None) for name in
           ("scope", "tier", "node_store_family", "detach", "request_id", "confirm", "plan_id")):
        return {"schema_version": 1, "ok": False, "action": action,
                "status": "refused",
                "target": {"kind": "remote", "name": remote}, "data": {},
                "error": {"code": "invalid_mode",
                          "message": "option is not valid for this host-memory action",
                          "retryable": False}}
    size = getattr(args, "size_gib", None)
    if size is None:
        size = 4
    if isinstance(size, bool) or not isinstance(size, int) or not 1 <= size <= 8:
        return {"schema_version": 1, "ok": False, "action": action,
                "status": "refused",
                "target": {"kind": "remote", "name": remote}, "data": {},
                "error": {"code": "invalid_size",
                          "message": "size must be from 1 through 8 GiB",
                          "retryable": False}}
    budget = 15 if args.budget is None else args.budget
    try:
        return host_memory_plan(remote, size_gib=size, budget_seconds=budget)
    except Exception as exc:
        code = getattr(exc, "code", None) or str(exc)
        if code not in {"unknown_remote", "remote_runtime_revision_mismatch",
                        "remote_service_ownership_unknown"}:
            code = "unknown_remote"
        return {"schema_version": 1, "ok": False, "action": action,
                "status": "refused",
                "target": {"kind": "remote", "name": remote}, "data": {},
                "error": {"code": code, "message": str(exc)[:240], "retryable": False}}


def _swap_apply_cli(args):
    """Execute confirmed host-memory apply or refuse invalid options."""
    action = args.action
    remote = getattr(args, "remote", None)
    target = {"kind": "remote", "name": remote} if remote else None
    if not remote:
        return {
            "schema_version": 1, "ok": False, "action": action,
            "status": "refused", "target": target, "data": {},
            "error": {"code": "remote_required",
                      "message": "--remote is required for host-memory operations",
                      "retryable": False},
        }
    if (getattr(args, "tier", None) is not None
            or any(getattr(args, name, None) for name in
                   ("scope", "tier", "node_store_family", "detach", "request_id", "size_gib"))):
        return {"schema_version": 1, "ok": False, "action": action,
                "status": "refused", "target": target, "data": {},
                "error": {"code": "invalid_mode",
                          "message": "option is not valid for this host-memory action",
                          "retryable": False}}
    if not bool(getattr(args, "confirm", False)):
        return {"schema_version": 1, "ok": False, "action": action,
                "status": "refused", "target": target, "data": {},
                "error": {"code": "confirmation_required",
                          "message": "swap-apply requires explicit confirmation of a current plan",
                          "retryable": False}}
    plan_id = getattr(args, "plan_id", None)
    if not plan_id:
        return {"schema_version": 1, "ok": False, "action": action,
                "status": "refused", "target": target, "data": {},
                "error": {"code": "plan_not_found",
                          "message": "--plan-id is required for swap-apply",
                          "retryable": False}}
    budget = 300 if getattr(args, "budget", None) is None else args.budget
    try:
        from sandbox.resources.context import host_memory_apply
        return host_memory_apply(remote, plan_id=plan_id, confirm=True, budget_seconds=budget)
    except Exception as exc:
        code = getattr(exc, "code", None) or str(exc)
        if code not in {"unknown_remote", "remote_runtime_revision_mismatch",
                        "remote_service_ownership_unknown"}:
            code = "unknown_remote"
        return {"schema_version": 1, "ok": False, "action": action,
                "status": "refused", "target": target, "data": {},
                "error": {"code": code, "message": str(exc)[:240], "retryable": False}}


def cmd_swap_plan(args) -> dict:
    return _swap_plan_cli(args)


def cmd_swap_apply(args) -> dict:
    return _swap_apply_cli(args)

def _swap_disable_cli(args) -> dict:
    remote = getattr(args, "remote", None)
    action = "swap-disable"
    target = {"kind": "remote", "name": str(remote or "unknown")}
    if not remote:
        return {
            "schema_version": 1, "ok": False, "action": action,
            "status": "refused", "target": target, "data": {},
            "error": {"code": "remote_required",
                      "message": "--remote is required for host-memory operations",
                      "retryable": False},
        }
    if (getattr(args, "tier", None) is not None
            or any(getattr(args, name, None) for name in
                   ("scope", "tier", "node_store_family", "detach", "request_id", "size_gib"))):
        return {"schema_version": 1, "ok": False, "action": action,
                "status": "refused", "target": target, "data": {},
                "error": {"code": "invalid_mode",
                          "message": "option is not valid for this host-memory action",
                          "retryable": False}}
    if not bool(getattr(args, "confirm", False)):
        return {"schema_version": 1, "ok": False, "action": action,
                "status": "refused", "target": target, "data": {},
                "error": {"code": "confirmation_required",
                          "message": "swap-disable requires explicit confirmation",
                          "retryable": False}}
    budget = 300 if getattr(args, "budget", None) is None else args.budget
    plan_id = getattr(args, "plan_id", None)
    try:
        from sandbox.resources.context import host_memory_disable
        result = host_memory_disable(remote, plan_id=plan_id, confirm=True, budget_seconds=budget)
        if isinstance(result, dict):
            result["action"] = action
        return result
    except Exception as exc:
        code = getattr(exc, "code", None) or str(exc)
        if code not in {"unknown_remote", "remote_runtime_revision_mismatch",
                        "remote_service_ownership_unknown"}:
            code = "unknown_remote"
        return {"schema_version": 1, "ok": False, "action": action,
                "status": "refused", "target": target, "data": {},
                "error": {"code": code, "message": str(exc)[:240], "retryable": False}}


def cmd_swap_disable(args) -> dict:
    return _swap_disable_cli(args)


def _swap_history_cli(args) -> dict:
    remote = getattr(args, "remote", None)
    action = "swap-history"
    target = {"kind": "remote", "name": str(remote or "unknown")}
    if not remote:
        return {
            "schema_version": 1, "ok": False, "action": action,
            "status": "refused", "target": target, "data": {},
            "error": {"code": "remote_required",
                      "message": "--remote is required for host-memory operations",
                      "retryable": False},
        }
    if any(getattr(args, name, None) for name in
           ("scope", "tier", "node_store_family", "detach", "request_id", "size_gib", "confirm", "plan_id")):
        return {
            "schema_version": 1, "ok": False, "action": action,
            "status": "refused", "target": target, "data": {},
            "error": {"code": "invalid_mode",
                      "message": "option is not valid for this host-memory action",
                      "retryable": False},
        }
    limit = getattr(args, "limit", None)
    if limit is None:
        limit = 288
    if not isinstance(limit, int) or limit < 1 or limit > 1000:
        return {
            "schema_version": 1, "ok": False, "action": action,
            "status": "refused", "target": target, "data": {},
            "error": {"code": "invalid_limit",
                      "message": "--limit must be between 1 and 1000",
                      "retryable": False},
        }
    budget = 15.0 if getattr(args, "budget", None) is None else float(args.budget)
    try:
        from sandbox.resources.context import host_memory_history
        return host_memory_history(
            remote,
            since=getattr(args, "since", None),
            until=getattr(args, "until", None),
            limit=limit,
            budget_seconds=budget,
        )
    except Exception as exc:
        code = getattr(exc, "code", None) or str(exc)
        if code not in {"unknown_remote", "remote_runtime_revision_mismatch",
                        "remote_service_ownership_unknown"}:
            code = "unknown_remote"
        return {
            "schema_version": 1, "ok": False, "action": action,
            "status": "refused", "target": target, "data": {},
            "error": {"code": code, "message": str(exc)[:240], "retryable": False},
        }


def cmd_swap_history(args) -> dict:
    return _swap_history_cli(args)


def _emit_host_memory(payload, json_output):
    if json_output:
        print(json.dumps(payload, sort_keys=True)); return
    target = (payload.get("target") or {}).get("name", "unknown")
    print(f"resources {payload.get('action')}: {payload.get('status')} ({target})")
    error = payload.get("error") or {}
    if error: print(f"  {error.get('code')}: {error.get('message')}")
    data = payload.get("data") or {}
    memory = data.get("memory") or {}
    if memory: print(f"  memory available: {_human_bytes(memory.get('available_bytes'))} / {_human_bytes(memory.get('total_bytes'))}")
    if "ownership" in data: print(f"  ownership: {data.get('ownership', 'unknown')}")
    swap_areas = data.get("swap_areas") or []
    if "swap_areas" in data:
        swap_total = sum(item.get("total_bytes", 0) for item in swap_areas
                         if isinstance(item.get("total_bytes"), int))
        swap_used = sum(item.get("used_bytes", 0) for item in swap_areas
                        if isinstance(item.get("used_bytes"), int))
        print(f"  swap used: {_human_bytes(swap_used)} / {_human_bytes(swap_total)}")
    monitor = data.get("monitor") or {}
    if monitor: print(f"  monitor: {monitor.get('freshness', 'unknown')}")
    eligibility = data.get("container_eligibility") or {}
    if eligibility: print(f"  container swap: {eligibility.get('state', 'unknown')}")
    counts = data.get("counts") or {}
    if counts: print(f"  samples: {counts.get('returned', 0)}; malformed: {counts.get('malformed', 0)}")


def _run_tier(args) -> dict:
    from sandbox.resources.context import reclaim_service

    requested_budget = (
        args.budget if args.budget is not None
        else 60 if args.action == "plan" else 900
    )
    remaining_budget = _remaining_status_budget(args, requested_budget)
    if args.action == "plan" and getattr(args, "remote", None) and getattr(
        args, "_invocation_deadline_monotonic", None
    ) is not None:
        remaining_budget -= _REMOTE_PLAN_TRANSPORT_GRACE_SECONDS
    if remaining_budget <= 0:
        return _budget_exhausted_payload(requested_budget, action=args.action)

    # Reclaim-service construction can resolve a remote and consume startup
    # time, so re-check the end-to-end budget before dispatching the provider.
    service = reclaim_service(getattr(args, "remote", None))
    remaining_budget = _remaining_status_budget(args, requested_budget)
    if args.action == "plan":
        if getattr(args, "remote", None) and getattr(
            args, "_invocation_deadline_monotonic", None
        ) is not None:
            remaining_budget -= _REMOTE_PLAN_TRANSPORT_GRACE_SECONDS
        if remaining_budget <= 0:
            return _budget_exhausted_payload(requested_budget, action=args.action)
        payload = service.plan(
            args.tier,
            budget_seconds=remaining_budget,
        )
        data = payload.get("data")
        if isinstance(data, dict):
            data["budget_seconds"] = float(requested_budget)
        return payload
    payload = service.cleanup(
        tier=args.tier, plan_id=getattr(args, "plan_id", None),
        confirm=bool(args.confirm), budget_seconds=remaining_budget,
    )
    # Hosted targets live on remotes; on the host itself the routine runs this pass.
    if (args.confirm and args.tier in {"safe", "all"} and getattr(args, "remote", None)
            and isinstance(payload, dict)):
        data = payload.get("data")
        if isinstance(data, dict):
            data["hosted_targets"] = _hosted_tier_pass(args.remote)
    return payload


def _hosted_tier_pass(remote_name: str) -> dict:
    """Spec 077: expired or merged temporary hosted targets, after the probe cleanup."""
    from sandbox.core._hosting import HostingError
    from sandbox.core._remote import get_remote
    from sandbox.hosting.lifetime import reaper

    try:
        entry = get_remote(remote_name)
        if not isinstance(entry, dict):
            return {"ok": False, "code": "remote_unknown", "error": f"no remote named {remote_name!r}"}
        return reaper.run_remote(entry, remote_name, confirm=True, trigger="safe_tier")
    except HostingError as exc:
        return {"ok": False, "code": getattr(exc, "code", "stack_reap_unavailable"),
                "error": str(getattr(exc, "detail", exc))[:300]}
    except (OSError, RuntimeError, ValueError) as exc:
        return {"ok": False, "code": "stack_reap_unavailable", "error": type(exc).__name__}


def cmd_resources(_cfg, args) -> None:
    action = args.action
    if getattr(args, "resource_id", None) and (
        action not in {"plan", "cleanup"} or getattr(args, "tier", None)
        or getattr(args, "node_store_family", None)
    ):
        from sandbox.resources.service import ResourceError, result
        _emit(result(False, action, status="refused", error=ResourceError(
            "--resource-id requires a scope plan or cleanup", "invalid_selection")), bool(args.json))
        raise SystemExit(1)
    if (getattr(args, "stop_at_available_bytes", None) is not None
        or getattr(args, "capacity_scope_id", None) is not None) and (
        action != "cleanup" or getattr(args, "tier", None) or getattr(args, "node_store_family", None)
    ):
        from sandbox.resources.service import ResourceError, result
        _emit(result(False, action, status="refused", error=ResourceError(
            "capacity stop flags require scope cleanup", "invalid_capacity_target")), bool(args.json))
        raise SystemExit(1)
    if action == "routine":
        payload = _run_routine(args)
        _emit_routine(payload, bool(args.json))
        if not payload.get("ok"):
            raise SystemExit(1)
        return
    if action in {"pin", "unpin", "pins"}:
        payload = _run_pins(args)
        _emit(payload, bool(args.json))
        if not payload.get("ok"):
            raise SystemExit(1)
        return
    if action != "schedule":
        invalid = _invalid_budget(args)
        if invalid is not None:
            emit = _emit_host_memory if action in _HOST_MEMORY_ACTIONS else _emit
            emit(invalid, bool(args.json))
            raise SystemExit(1)
    stray = ("<name>" if getattr(args, "name", None) is not None
             else "--local" if getattr(args, "pin_local", False) else None)
    if stray:
        from sandbox.resources.service import ResourceError, result
        payload = result(False, action, status="refused", error=ResourceError(
            f"{stray} is valid only for resources pin, unpin and pins", "invalid_mode",
        ))
        _emit(payload, bool(args.json))
        raise SystemExit(1)
    routine_flag = next((flag for flag, dest in _ROUTINE_FLAGS
                         if getattr(args, dest, None) not in (None, False)), None)
    if routine_flag:
        from sandbox.resources.service import ResourceError, result
        payload = result(False, action, status="refused", error=ResourceError(
            f"{routine_flag} is valid only for resources routine", "invalid_mode",
        ))
        _emit(payload, bool(args.json))
        raise SystemExit(1)
    if action == "swap-status":
        payload = _host_memory_cli(args)
        _emit_host_memory(payload, bool(args.json))
        if not payload.get("ok"):
            raise SystemExit(1)
        return
    if action in {"swap-plan", "swap-apply", "swap-history", "swap-disable"}:
        if action == "swap-plan":
            payload = _swap_plan_cli(args)
        elif action == "swap-apply":
            payload = _swap_apply_cli(args)
        elif action == "swap-disable":
            payload = _swap_disable_cli(args)
        else:
            payload = _swap_history_cli(args)
        _emit_host_memory(payload, bool(args.json))
        if not payload.get("ok"):
            raise SystemExit(1)
        return
    host_only = next((flag for flag, value in (
        ("--operation", getattr(args, "operation", None)),
        ("--size-gib", getattr(args, "size_gib", None)),
        ("--since", getattr(args, "since", None)),
        ("--until", getattr(args, "until", None)),
        ("--limit", getattr(args, "limit", None)),
    ) if value is not None), None)
    if host_only:
        from sandbox.resources.service import ResourceError, result
        payload = result(False, action, status="refused", error=ResourceError(
            f"{host_only} is valid only for host-memory resource actions",
            "invalid_mode",
        ))
        _emit(payload, bool(args.json))
        raise SystemExit(1)
    if action == "status" and bool(getattr(args, "worker", False)):
        from sandbox.resources.detached import run_worker
        worker_status = run_worker(args)
        if worker_status:
            raise SystemExit(worker_status)
        return
    if bool(getattr(args, "detach", False)) and action != "status":
        from sandbox.resources.service import ResourceError, result
        payload = result(
            False, action, status="failed",
            error=ResourceError(
                "--detach is valid only for resources status", "invalid_mode",
            ),
        )
        _emit(payload, bool(args.json))
        raise SystemExit(1)
    if getattr(args, "request_id", None) and not bool(getattr(args, "detach", False)):
        from sandbox.resources.service import ResourceError, result
        payload = result(
            False, action, status="failed",
            error=ResourceError(
                "--request-id requires --detach", "invalid_mode",
            ),
        )
        _emit(payload, bool(args.json))
        raise SystemExit(1)
    if (getattr(args, "activate", False) or getattr(args, "deactivate", False)) and action != "schedule":
        from sandbox.resources.schedule import ScheduleError
        payload = _schedule_envelope(
            getattr(args, "remote", None),
            ok=False,
            status="refused",
            error=ScheduleError(
                "--activate and --deactivate are valid only for resources schedule",
                "invalid_mode",
            ),
        )
        _emit(payload, bool(args.json))
        raise SystemExit(1)
    if action == "schedule":
        payload = _run_schedule(args)
        _emit(payload, bool(args.json))
        if not payload.get("ok"):
            raise SystemExit(1)
        return
    if action == "monitor":
        payload = _run_monitor(args)
        _emit(payload, bool(args.json))
        if not payload.get("ok"):
            raise SystemExit(1)
        return
    if getattr(args, "scheduled", False) or getattr(args, "dry_run", False):
        from sandbox.resources.service import ResourceError, result
        flag = "--scheduled" if getattr(args, "scheduled", False) else "--dry-run"
        payload = result(
            False, action, status="failed",
            error=ResourceError(
                f"{flag} is valid only for resources monitor", "invalid_mode",
            ),
        )
        _emit(payload, bool(args.json))
        raise SystemExit(1)
    if getattr(args, "tier", None) and getattr(args, "scope", None):
        from sandbox.resources.service import ResourceError, result
        _emit(result(
            False, action, status="failed",
            error=ResourceError("--tier and --scope are mutually exclusive",
                                "invalid_mode"),
        ), bool(args.json))
        raise SystemExit(1)
    if getattr(args, "node_store_family", None):
        from sandbox.resources.service import ResourceError, result
        if action not in {"plan", "cleanup"} or args.scope or args.tier:
            payload = result(False, action, status="refused", error=ResourceError(
                "--node-store-family is exclusive to node-store plan/cleanup",
                "invalid_mode",
            ))
        elif action == "plan" and args.plan_id:
            payload = result(False, action, status="refused", error=ResourceError(
                "node-store plan does not accept --plan-id", "invalid_mode",
            ))
        elif action == "plan":
            payload = node_store_service(getattr(args, "remote", None)).plan(
                args.node_store_family,
                budget_seconds=args.budget if args.budget is not None else 30,
            )
        elif not args.plan_id:
            payload = result(False, action, status="refused", error=ResourceError(
                "node-store cleanup requires --plan-id", "plan_not_found",
            ))
        else:
            payload = node_store_service(getattr(args, "remote", None)).apply(
                args.plan_id, family=args.node_store_family,
                confirm=bool(args.confirm),
                budget_seconds=args.budget if args.budget is not None else 60,
            )
        _emit(payload, bool(args.json))
        if not payload.get("ok"):
            raise SystemExit(1)
        return
    if getattr(args, "tier", None) and action == "status":
        from sandbox.resources.service import ResourceError, result
        _emit(result(
            False, action, status="failed",
            error=ResourceError("--tier is valid only for plan and cleanup",
                                "invalid_mode"),
        ), bool(args.json))
        raise SystemExit(1)
    if _tier_action(args):
        payload = _run_tier(args)
        _emit(payload, bool(args.json))
        if not payload.get("ok"):
            raise SystemExit(1)
        return
    progress = (
        None if args.json
        else lambda category: print(f"  measuring: {category}")
    )
    if action == "status":
        fast = bool(getattr(args, "fast", False))
        refresh = bool(getattr(args, "refresh", False))
        if fast and refresh:
            from sandbox.resources.service import ResourceError, result
            payload = result(
                False, "status", status="failed",
                error=ResourceError(
                    "--fast and --refresh are mutually exclusive",
                    "invalid_mode",
                ),
            )
            _emit(payload, bool(args.json))
            raise SystemExit(1)
        if getattr(args, "detach", False):
            from sandbox.resources.detached import start
            payload = start(args)
            _emit(payload, bool(args.json))
            if not payload.get("ok"):
                raise SystemExit(1)
            return
        default_budget = 10 if fast else 900 if refresh else 15
        requested_budget = (
            args.budget if args.budget is not None else default_budget
        )
        remaining_budget = _remaining_status_budget(args, requested_budget)
        if remaining_budget == 0:
            _emit(_budget_exhausted_payload(requested_budget), bool(args.json))
            raise SystemExit(1)
        service = resource_service(getattr(args, "remote", None))
        # Service construction may resolve a remote and is part of startup too.
        remaining_budget = _remaining_status_budget(args, requested_budget)
        if remaining_budget == 0:
            _emit(_budget_exhausted_payload(requested_budget), bool(args.json))
            raise SystemExit(1)
        status_kwargs = {
            "thorough": bool(args.thorough or args.deep) and not fast,
            "budget_seconds": remaining_budget,
            "progress": progress,
            "deep": bool(args.deep or fast or refresh),
        }
        if fast or refresh:
            # Keep the default call compatible with providers that predate
            # the cached host directory index.
            status_kwargs["directory_cache"] = (
                "cache_only" if fast else "refresh"
            )
        with _status_cancellation(args.cancelled) as cancellation:
            status_kwargs["cancelled"] = cancellation
            payload = service.status(**status_kwargs)
        _restore_requested_budget(payload, requested_budget)
    elif action == "plan":
        if args.cancelled:
            from sandbox.resources.service import ResourceError, result
            payload = result(
                False, "plan", status="failed",
                error=ResourceError(
                    "--cancelled is valid only for resources status",
                    "invalid_mode",
                ),
            )
            _emit(payload, bool(args.json))
            raise SystemExit(1)
        if args.deep:
            from sandbox.resources.service import ResourceError, result
            payload = result(
                False, "plan", status="failed",
                error=ResourceError(
                    "--deep is valid only for resources status",
                    "invalid_mode",
                ),
            )
            _emit(payload, bool(args.json))
            raise SystemExit(1)
        if not args.scope:
            from sandbox.resources.service import ResourceError, result
            payload = result(
                False, "plan", status="failed",
                error=ResourceError("--scope is required", "invalid_scope"),
            )
        else:
            requested_budget = args.budget if args.budget is not None else 60
            remaining_budget = _remaining_status_budget(args, requested_budget)
            if remaining_budget <= 0:
                _emit(
                    _budget_exhausted_payload(requested_budget, action="plan"),
                    bool(args.json),
                )
                raise SystemExit(1)
            plan_budget = remaining_budget
            if getattr(args, "remote", None) and getattr(
                args, "_invocation_deadline_monotonic", None
            ) is not None:
                plan_budget = remaining_budget - _REMOTE_PLAN_TRANSPORT_GRACE_SECONDS
                if plan_budget <= 0:
                    _emit(
                        _budget_exhausted_payload(requested_budget, action="plan"),
                        bool(args.json),
                    )
                    raise SystemExit(1)
            service = resource_service(getattr(args, "remote", None))
            selection = getattr(args, "resource_id", None)
            payload = service.plan(
                args.scope,
                thorough=bool(args.thorough),
                budget_seconds=plan_budget,
                progress=progress,
                **({"resource_ids": tuple(selection)} if selection is not None else {}),
            )
            data = payload.get("data")
            if isinstance(data, dict):
                data["budget_seconds"] = float(requested_budget)
    else:
        cleanup_options = {}
        if getattr(args, "resource_id", None) is not None:
            cleanup_options["resource_ids"] = tuple(args.resource_id)
        if getattr(args, "stop_at_available_bytes", None) is not None:
            cleanup_options["stop_at_available_bytes"] = args.stop_at_available_bytes
        if getattr(args, "capacity_scope_id", None) is not None:
            cleanup_options["capacity_scope_id"] = args.capacity_scope_id
        service = resource_service(getattr(args, "remote", None))
        if args.cancelled:
            from sandbox.resources.service import ResourceError, result
            payload = result(
                False, "cleanup", status="refused",
                error=ResourceError(
                    "--cancelled is valid only for resources status",
                    "invalid_mode",
                ),
            )
            _emit(payload, bool(args.json))
            raise SystemExit(1)
        if args.deep:
            from sandbox.resources.service import ResourceError, result
            payload = result(
                False, "cleanup", status="refused",
                error=ResourceError(
                    "--deep is valid only for resources status",
                    "invalid_mode",
                ),
            )
            _emit(payload, bool(args.json))
            raise SystemExit(1)
        if not args.plan_id and args.scope and not args.confirm:
            from sandbox.resources.service import ResourceError, result
            payload = result(
                False, "cleanup", status="refused",
                error=ResourceError(
                    "resource cleanup requires explicit confirmation",
                    "confirmation_required",
                ),
            )
        elif not args.plan_id and args.scope:
            plan_payload = service.plan(
                args.scope,
                thorough=bool(args.thorough),
                budget_seconds=args.budget if args.budget is not None else 60,
                progress=progress,
                **({"resource_ids": tuple(args.resource_id)} if getattr(args, "resource_id", None) else {}),
            )
            plan_data = plan_payload.get("data")
            plan_id = (
                plan_data.get("plan_id")
                if isinstance(plan_data, dict) else None
            )
            if not plan_payload.get("ok"):
                payload = plan_payload
            elif not isinstance(plan_id, str) or not plan_id:
                from sandbox.resources.service import ResourceError, result
                payload = result(
                    False, "cleanup", status="failed", data=plan_data or {},
                    error=ResourceError(
                        "cleanup plan did not return a plan id", "plan_not_found",
                    ),
                )
            else:
                payload = service.cleanup(plan_id, confirm=True, **cleanup_options)
        elif not args.plan_id:
            from sandbox.resources.service import ResourceError, result
            payload = result(
                False, "cleanup", status="refused",
                error=ResourceError("--plan-id is required", "plan_not_found"),
            )
        else:
            payload = service.cleanup(args.plan_id, confirm=bool(args.confirm), **cleanup_options)
    if action == "status" and getattr(args, "remote", None):
        from sandbox.core._remote import get_remote
        registration = get_remote(args.remote) or {}
        payload.setdefault("data", {})["storage_floor_gb"] = registration.get("storage_floor_gb", 0)
        if not args.json:
            floor = registration.get("storage_floor_gb", 0)
            print("remote storage reservation floor: " + (f"{floor} GiB" if floor else "disabled"))
    _emit(payload, bool(args.json))
    if not payload.get("ok"):
        raise SystemExit(1)


register_specs((CommandSpec(
    name="resources",
    handler=cmd_resources,
    owner=__name__,
    order=205,
    configure=configure_parser,
    scope="global",
    destructive=True,
),))
