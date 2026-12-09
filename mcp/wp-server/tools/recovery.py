"""Scoped recovery planning and protected capture tools."""
from __future__ import annotations

from pathlib import Path

from app import SANDBOX_ROOT, mcp


def _service(destination: str | None = None):
    from sandbox.recovery.context import recovery_service
    return recovery_service(SANDBOX_ROOT, destination=destination)


@mcp.tool()
def recovery_profiles(remote: str | None = None) -> dict:
    """List committed non-secret recovery profile identifiers."""
    return _service().profiles(remote)


@mcp.tool()
def recovery_plan(remote: str | None = None, profiles: list[str] | None = None) -> dict:
    """Build a side-effect-free recovery plan for all or selected profiles."""
    return _service().plan(tuple(profiles or ()), remote)


@mcp.tool()
def recovery_list(remote: str | None = None) -> dict:
    """List complete manifests and incomplete recovery objects without mutation."""
    return _service().list(remote)


@mcp.tool()
def recovery_verify(backup_id: str, remote: str | None = None) -> dict:
    """Download and verify a recovery manifest and ciphertext hash without restore."""
    return _service().verify(backup_id, remote)


@mcp.tool()
def recovery_create(remote: str | None = None, backup_id: str | None = None,
                    profiles: list[str] | None = None,
                    artifacts: dict[str, str] | None = None,
                    confirm: bool = False) -> dict:
    """Capture explicit artifacts or controller-materialized profiles.

    Secrets are inherited by the configured capture/controller adapters, never
    accepted as tool arguments.
    """
    from sandbox.recovery.errors import RecoveryError, result
    if not confirm:
        return result(False, "create", remote=remote,
                      error=RecoveryError("recovery create requires confirmation", "confirmation_required"))
    if not backup_id:
        return result(False, "create", remote=remote,
                      error=RecoveryError("backup_id is required", "missing_backup_id"))
    if not profiles:
        return result(False, "create", remote=remote,
                      error=RecoveryError("at least one profile is required", "missing_profiles"))
    try:
        materialized = {name: Path(source) for name, source in (artifacts or {}).items()}
    except (TypeError, ValueError):
        return result(False, "create", remote=remote,
                      error=RecoveryError("artifacts must map names to paths", "invalid_artifact"))
    service = _service()
    if materialized:
        return service.create(backup_id, materialized, tuple(profiles), confirm=True, remote=remote)
    # Empty artifact maps are not permission to discover host paths locally.
    # A configured controller adapter must resolve the symbolic declarations
    # and return validated artifacts through the same service boundary.
    return service.create_materialized(
        backup_id, tuple(profiles), confirm=True, remote=remote,
    )


@mcp.tool()
def recovery_capture(remote: str, backup_id: str, profiles: list[str],
                     confirm: bool = False) -> dict:
    """Start or replay a detached server-side capture after explicit confirmation."""
    return _service().server_capture_start(
        remote, backup_id, tuple(profiles or ()), confirm=confirm)


@mcp.tool()
def recovery_capture_status(remote: str, backup_id: str) -> dict:
    """Read one server capture without requiring Drive or a passphrase."""
    return _service().server_capture_status(remote, backup_id)


@mcp.tool()
def recovery_promote(remote: str, backup_id: str, destination: str | None = None,
                     confirm: bool = False) -> dict:
    """Promote a retained server capture through the encrypted Drive pipeline."""
    return _service(destination).server_capture_promote(
        remote, backup_id, confirm=confirm)


@mcp.tool()
def recovery_restore_plan(backup_id: str, remote: str | None = None, profiles: list[str] | None = None) -> dict:
    """Build a non-mutating restore plan; it never writes a target."""
    return _service().restore_plan(backup_id, tuple(profiles or ()), remote=remote)


@mcp.tool()
def recovery_restore_apply(backup_id: str, remote: str | None = None, confirm: bool = False) -> dict:
    """Reserved protected operation; live restore adapters are not configured by this tool."""
    from sandbox.recovery.errors import RecoveryError, result
    if not confirm:
        return result(False, "restore", remote=remote,
                      error=RecoveryError("restore apply requires confirmation", "confirmation_required"))
    return result(False, "restore", remote=remote, error=RecoveryError(
        "restore apply requires disposable target adapters", "recovery_not_configured"))


@mcp.tool()
def recovery_schedule_plan(remote: str | None = None, profiles: list[str] | None = None) -> dict:
    """Render disabled systemd recovery units; this never installs or enables them."""
    from sandbox.recovery.errors import RecoveryError, result
    from sandbox.recovery.scheduler import build_schedule_policy, render_systemd_units
    chosen = tuple(profiles or ()) or tuple(profile.profile_id for profile in _service().catalog.profiles)
    policy = build_schedule_policy("recovery-daily", chosen, "daily", remote=remote)
    try:
        units = render_systemd_units(policy)
    except RecoveryError as exc:
        return result(False, "schedule", remote=remote, error=exc)
    return result(True, "schedule", remote=remote, status="planned", data={"units": units})


@mcp.tool()
def recovery_retention_plan(remote: str | None = None, keep_count: int = 1,
                            minimum_age_days: int = 0) -> dict:
    """Build a verified, non-destructive retention plan; deletion remains protected."""
    return _service().retention_plan(
        remote, keep_count=keep_count, minimum_age_days=minimum_age_days,
    )


@mcp.tool()
def recovery_retention(remote: str | None = None, backup_id: str | None = None,
                       confirm: bool = False) -> dict:
    """Review server capture retention, or retire one capture after confirmation."""
    return _service().server_capture_retention(
        remote, backup_id, confirm=confirm)
