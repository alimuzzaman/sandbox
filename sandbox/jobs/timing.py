"""Fixed operation labels and durations from the durable lifecycle timestamps."""
from __future__ import annotations

from datetime import datetime
import json
from pathlib import PurePath


_HOST_ACTIONS = {
    "apply": (),
    "destroy": (),
    "exec": (),
    "plan": (),
    "recover": (),
    "refresh-front-door": (),
    "retire-delivery": (),
    "status": (),
    "tailnet-name": (),
    "follow": ("add", "kick", "key", "pause", "remove", "resume", "run-now", "status"),
    "stack": ("down", "limits", "list", "reap", "sweep", "ttl", "up"),
}
_HOST_OPERATIONS = {"host " + action for action in _HOST_ACTIONS} | {
    f"host {action} {subaction}"
    for action, subactions in _HOST_ACTIONS.items()
    for subaction in subactions
}
_JOB_OPERATIONS = {
    "ci", "e2e", "exec", "matrix", "plan", "plugin-check", "resource-scan", "resources",
    "runtime-exec", "server-cli", "test", "wordpress-exec",
}


def _operation(row: dict) -> str | None:
    kind = row.get("kind")
    if not isinstance(kind, str) or kind not in _JOB_OPERATIONS:
        return None
    if kind != "server-cli":
        return kind
    # Another controller may already have projected this row. Only accept
    # labels from the same fixed vocabulary used for local rows.
    projected = row.get("operation")
    if isinstance(projected, str) and projected in _HOST_OPERATIONS:
        return projected
    command = row.get("command_json")
    if not isinstance(command, str) or len(command) > 65_536:
        return kind
    try:
        argv = json.loads(command)
    except ValueError:
        return kind
    if (not isinstance(argv, list) or not argv or any(not isinstance(value, str) for value in argv)
            or PurePath(argv[0]).name not in {"sb", "sandbox"}):
        return kind
    from sandbox.application.server_cli import _command_head, ServerCLIUnavailable
    try:
        head = _command_head(tuple(argv[1:]))
    except ServerCLIUnavailable:
        return kind
    if len(head) < 2 or head[0] != "host" or head[1] not in _HOST_ACTIONS:
        return kind
    action = head[1]
    if len(head) >= 3 and head[2] in _HOST_ACTIONS[action]:
        return f"host {action} {head[2]}"
    return f"host {action}"


def _timestamp(value: object) -> datetime | None:
    if not isinstance(value, str) or len(value) > 64:
        return None
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError:
        return None
    return stamp if stamp.tzinfo is not None else None


def _seconds(start: datetime | None, finish: datetime | None) -> float | None:
    if start is None or finish is None:
        return None
    elapsed = (finish - start).total_seconds()
    return round(elapsed, 6) if elapsed >= 0 else None


def job_timing(row: dict) -> dict:
    """Project only observed intervals. Open or inconsistent intervals are null."""
    accepted, queued, started, finished = (
        _timestamp(row.get(key)) for key in ("accepted_at", "queued_at", "started_at", "finished_at")
    )
    operation = _operation(row)
    intervals = {
        "accepted_to_start_seconds": _seconds(accepted, started),
        "queued_seconds": _seconds(queued, started or finished),
        "run_seconds": _seconds(started, finished),
        "total_seconds": _seconds(accepted, finished),
    }
    if operation is None and all(value is None for value in intervals.values()):
        return {}
    return {"operation": operation, "timing": intervals}


def timing_text(row: dict) -> str:
    timing = row.get("timing") or {}
    parts = [f"{label}={timing[key]:.2f}s" for key, label in (
        ("accepted_to_start_seconds", "to start"), ("queued_seconds", "queued"),
        ("run_seconds", "ran"), ("total_seconds", "total"),
    ) if type(timing.get(key)) in (int, float)]
    return "  ".join(([row["operation"]] if row.get("operation") else []) + parts)
