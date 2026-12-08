"""Operator guidance for workspace lifecycle results.

The runtime's JSON payloads stay as they are; this module only explains them,
on the controller (remote lifecycle results) and in the CLI's text output.
"""

from __future__ import annotations

from typing import Any

# Lifecycle states that mean the workspace no longer exists as a usable one.
_NOT_READY_REPORTED = frozenset({
    "destroyed", "tombstoned", "destroying", "resetting", "indeterminate",
})


def checkout_retention(remote_name: str | None = None, checkout_name: str | None = None) -> dict[str, Any]:
    """Why ``destroy`` kept a checkout, and the supported way to remove it.

    A job-reference workspace records the deploy-src checkout its job ran in
    but does not own it, so ``workspace destroy`` removes only the workspace's
    own directory and index state. The checkout is reclaimed by the retention
    commands, which apply the reclaim safety rules (live stacks and active jobs
    stay protected).
    """
    target = f" --remote {remote_name}" if remote_name else ""
    name = checkout_name or "<checkout-name>"
    return {
        "reason": "checkout_not_owned_by_workspace",
        "detail": ("the workspace only referenced its deploy-src checkout, so "
                   "destroy left it in place; reclaim it with workspace "
                   "release and targeted reap"),
        "commands": [
            f"./sb workspace reap --checkout {name}{target} --dry-run",
            f"./sb workspace release {name}{target}",
            f"./sb workspace reap --checkout {name}{target} --confirm",
        ],
    }


def lifecycle_lines(action: str, label: str, result: dict[str, Any], *,
                    remote_name: str | None = None) -> list[str]:
    """Text lines for ``workspace create|status|reset|destroy``."""
    if result.get("ok") is False:
        lines = [f"{label}: {result.get('code', 'failed')}"]
        workspace_ids = result.get("workspace_ids")
        if isinstance(workspace_ids, list) and workspace_ids:
            lines.append("  workspace ids: " + ", ".join(str(item) for item in workspace_ids))
        if isinstance(result.get("next_step"), str):
            lines.append(f"  next: {result['next_step']}")
        return lines
    state = result.get("state") or result.get("lifecycle")
    if action == "status" and isinstance(state, str) and state in _NOT_READY_REPORTED:
        line = f"{label}: {state}"
        if isinstance(result.get("workspace_id"), str):
            line += f" ({result['workspace_id']})"
        lines = [line]
    else:
        lines = [f"{label}: ok"]
    if result.get("checkout_retained") is True:
        hint = result.get("checkout_retention")
        if not isinstance(hint, dict):
            hint = checkout_retention(remote_name)
        lines.append(f"  checkout retained: {hint.get('detail')}")
        lines.extend(f"    {command}" for command in hint.get("commands") or ())
    return lines


def reap_filter_header_lines(data: dict[str, Any]) -> list[str]:
    """Header lines describing a targeted ``workspace reap --checkout`` filter."""
    lines: list[str] = []
    selected = data.get("selected_checkouts")
    if isinstance(selected, list) and selected:
        lines.append(f"  selected checkouts: {', '.join(str(item) for item in selected)}")
    omitted = data.get("other_entries_omitted")
    if isinstance(omitted, int) and not isinstance(omitted, bool) and omitted > 0:
        lines.append(f"  other entries omitted: {omitted}")
    return lines


def reap_empty_selection_lines(data: dict[str, Any]) -> list[str]:
    """Notice when a targeted ``workspace reap --checkout`` matched nothing."""
    if (data.get("selected_checkouts") and not data.get("candidates")
            and not data.get("skipped") and not data.get("outcomes")):
        return ["  no matching checkouts found"]
    return []
