"""Non-secret shapes of a secret store and the grant one worker acts under."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import hmac
from pathlib import Path
import re
from typing import Literal

from sandbox.secrets.models import SecretBrokerError
from sandbox.secrets.ownership.models import Destination, canonical_json


STORE_NAME_PATTERN = re.compile(r"\A[A-Z_][A-Z0-9_]{0,127}\Z")
CAPABILITIES = ("read", "write")
OPERATIONS = ("create", "replace")
MAX_NAMES = 100
Capability = Literal["read", "write"]


def authority_mismatch() -> SecretBrokerError:
    return SecretBrokerError("authority_mismatch", "secret store grant does not match its registration")


@dataclass(frozen=True)
class SecretStore:
    """One registration: exact place, exact folders, and what a login may do there."""

    name: str
    domain: Literal["office", "personal"]
    endpoint: str
    project_id: str
    environment: str
    folders: tuple[str, ...]
    read_client_id: str
    write_client_id: str | None
    operations: tuple[str, ...]
    confirm_writes: bool
    timeout_seconds: int

    def client_for(self, capability: str) -> str:
        client = {"read": self.read_client_id, "write": self.write_client_id}.get(capability)
        if client is None:
            raise SecretBrokerError(
                "store_read_only", "this secret store is registered for reading only")
        return client

    def as_registered(self) -> dict:
        """The document form of this registration; it holds no secret."""
        return {
            "domain": self.domain, "endpoint": self.endpoint, "projectId": self.project_id,
            "environment": self.environment, "folders": list(self.folders),
            "readClientId": self.read_client_id, "writeClientId": self.write_client_id,
            "operations": list(self.operations), "confirmWrites": self.confirm_writes,
            "timeoutSeconds": self.timeout_seconds,
        }

    def digest(self, capability: str, *, home: str) -> str:
        """Bind a stored login to everything it was approved for.

        Key names are left out on purpose: a store takes names that do not exist yet.
        A change of the write rules leaves the login that only reads in place.
        """
        payload = {
            "version": 1, "kind": "store", "home": home, "store": self.name,
            "capability": capability, "clientId": self.client_for(capability),
            "domain": self.domain, "endpoint": self.endpoint, "projectId": self.project_id,
            "environment": self.environment, "folders": list(self.folders),
            "timeoutSeconds": self.timeout_seconds,
        }
        if capability == "write":
            payload["operations"] = list(self.operations)
            payload["confirmWrites"] = self.confirm_writes
        return "s1-" + hashlib.sha256(canonical_json(payload)).hexdigest()

    def grant(self, capability: Capability, folder: str, names: tuple[str, ...], *,
              home: object) -> "StoreGrant":
        root = str(Path(home).expanduser().resolve())
        grant = StoreGrant(
            store=self, capability=capability, names=tuple(names), home=root,
            authority_digest=self.digest(capability, home=root),
            destination=Destination(
                endpoint=self.endpoint, project_id=self.project_id, environment=self.environment,
                path=folder, read_client_id=self.read_client_id,
                create_client_id=self.write_client_id, timeout_seconds=self.timeout_seconds),
        )
        validate_store_grant(grant)
        return grant


@dataclass(frozen=True)
class StoreGrant:
    """What one worker may do: one capability, one folder, these names."""

    store: SecretStore
    capability: Capability
    destination: Destination
    names: tuple[str, ...]      # Empty only for a login or for a test of the login.
    home: str
    authority_digest: str       # "s1-..."

    @property
    def client_id(self) -> str:
        return self.store.client_for(self.capability)


def validate_store_grant(grant: object) -> None:
    """Recompute a grant from its registration before any credential or network use."""
    if type(grant) is not StoreGrant or type(grant.store) is not SecretStore:
        raise authority_mismatch()
    store, place = grant.store, grant.destination
    if grant.capability not in CAPABILITIES or type(place) is not Destination:
        raise authority_mismatch()
    if (not isinstance(grant.home, str) or not Path(grant.home).is_absolute()
            or str(Path(grant.home).resolve()) != grant.home):
        raise authority_mismatch()
    if (place.path not in store.folders or place.endpoint != store.endpoint
            or place.project_id != store.project_id or place.environment != store.environment
            or place.timeout_seconds != store.timeout_seconds or place.gateway != "none"):
        raise authority_mismatch()
    names = grant.names
    if (type(names) is not tuple or len(names) > MAX_NAMES or len(set(names)) != len(names)
            or any(not isinstance(name, str) or not STORE_NAME_PATTERN.match(name) for name in names)):
        raise authority_mismatch()
    expected = store.digest(grant.capability, home=grant.home)
    if (not isinstance(grant.authority_digest, str) or not grant.authority_digest.isascii()
            or not hmac.compare_digest(expected, grant.authority_digest)):
        raise authority_mismatch()
