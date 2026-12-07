"""Controller metadata replicas for owner-local hosted targets.

Effect authority remains the canonical host lease and gate. These records do
not grant effects and do not add an alternative host lock namespace.
"""
from __future__ import annotations

from sandbox.hosting.names import TARGET_PART_RE
from sandbox.hosting.recovery.repository import RecoveryRepository

from .local import require_current
from .models import EndpointRefusal, OwnerLocal


def owner_repository(owner: OwnerLocal) -> RecoveryRepository:
    require_current(owner)
    root = owner.home / "runtime" / "hosting" / "local-replicas" / owner.identity
    return RecoveryRepository(state_path=root / "hosts.json", lock_dir=root / "locks")


def owner_state_key(project: str, environment: str) -> str:
    if (not isinstance(project, str) or not TARGET_PART_RE.fullmatch(project)
            or not isinstance(environment, str) or not TARGET_PART_RE.fullmatch(environment)):
        raise EndpointRefusal("host_target_invalid", "invalid owner-local target components")
    # 'owner' is this replica's fixed namespace, never a remote registration.
    return f"owner/{project}/{environment}"


def owner_record(owner: OwnerLocal, project: str, environment: str) -> dict:
    key = owner_state_key(project, environment)
    record = (owner_repository(owner).load().get("hosts") or {}).get(key)
    if not isinstance(record, dict):
        raise EndpointRefusal("host_target_unknown", "owner-local host target is not recorded")
    if (record.get("endpoint") != owner.public()
            or record.get("owner_authority_digest") != owner.authority_digest):
        raise EndpointRefusal("host_target_invalid", "owner-local target authority changed or is foreign")
    return record
