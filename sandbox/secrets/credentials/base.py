"""Credential-store contract and stable, non-secret credential locators."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import hashlib
import json
from typing import TYPE_CHECKING, Literal, Protocol

from sandbox.secrets.models import (
    CredentialLocator,
    CredentialState,
    InfisicalSourcePolicy,
    SecretBrokerError,
)
from sandbox.secrets.provider_identity import canonical_https_origin

if TYPE_CHECKING:
    from sandbox.secrets.ownership.models import Grant
    from sandbox.secrets.stores.models import StoreGrant


CREDENTIAL_SERVICE = "sandbox.secret-manager.v1"
_SAFE_MESSAGES = {
    "credential_backend_unavailable": "approved controller credential store is unavailable",
    "credential_locked": "approved controller credential store is locked",
    "credential_missing": "controller credential is not present in the approved store",
    "credential_exists": "controller credential already exists; use explicit replace intent",
    "credential_store_failed": "approved controller credential store operation failed",
}


class CredentialStoreError(SecretBrokerError):
    """A stable credential-store failure that never carries backend detail."""

    def __init__(self, code: str) -> None:
        super().__init__(code, _SAFE_MESSAGES.get(code, _SAFE_MESSAGES["credential_store_failed"]))


def _policy_field(policy: object, attribute: str, config_key: str) -> object:
    if isinstance(policy, Mapping):
        return policy.get(config_key, policy.get(attribute))
    return getattr(policy, attribute, None)


def locator_for_policy(policy: InfisicalSourcePolicy | Mapping[str, object] | object) -> CredentialLocator:
    """Derive a v2 locator bound to endpoint and complete config authority.

    There is intentionally no fallback to the old v1 locator.  Reusing it after
    an endpoint or profile change would turn migration into the exfiltration
    path this binding is meant to close.
    """
    # Keep the legacy path lazy; ownership grants require their own recomputed
    # authority and service namespace before any native backend access.
    if (type(policy).__module__ == "sandbox.secrets.ownership.models"
            and type(policy).__name__ == "Grant"):
        return locator_for_ownership(policy)
    if (type(policy).__module__ == "sandbox.secrets.stores.models"
            and type(policy).__name__ == "StoreGrant"):
        return locator_for_store(policy)
    alias = _policy_field(policy, "alias", "alias")
    endpoint = _policy_field(policy, "endpoint", "endpoint")
    project_id = _policy_field(policy, "project_id", "projectId")
    client_id = _policy_field(policy, "client_id", "clientId")
    if any(not isinstance(item, str) or not item for item in (alias, endpoint, project_id, client_id)):
        raise CredentialStoreError("credential_store_failed")
    try:
        endpoint = canonical_https_origin(endpoint)
    except ValueError:
        raise CredentialStoreError("credential_store_failed") from None
    authority = _policy_field(policy, "authority_digest", "authorityDigest")
    if authority is None:
        # Typed policies used outside the composition root still bind every
        # source selector. Production descriptors carry a stronger digest that
        # also covers MCP grants and fixed profiles.
        source_payload = {
            "endpoint": endpoint,
            "project": project_id,
            "environment": _policy_field(policy, "environment", "environment"),
            "path": _policy_field(policy, "path", "path"),
            "key": _policy_field(policy, "key", "key"),
            "client": client_id,
            "mcp_modes": sorted(_policy_field(policy, "mcp_modes", "mcpModes") or ()),
            "timeout": _policy_field(policy, "timeout_seconds", "timeoutSeconds"),
        }
        try:
            encoded_source = json.dumps(
                source_payload, ensure_ascii=True, sort_keys=True, separators=(",", ":"),
            ).encode("ascii")
        except (TypeError, UnicodeEncodeError):
            raise CredentialStoreError("credential_store_failed") from None
        authority = "a1-" + hashlib.sha256(encoded_source).hexdigest()
    if (
        not isinstance(authority, str)
        or len(authority) != 67
        or not authority.startswith("a1-")
        or any(char not in "0123456789abcdef" for char in authority[3:])
    ):
        raise CredentialStoreError("credential_store_failed")
    payload = json.dumps(
        {
            "version": 2, "source": alias, "endpoint": endpoint,
            "project": project_id, "client": client_id, "authority": authority,
        },
        ensure_ascii=True, sort_keys=True, separators=(",", ":"),
    ).encode("ascii")
    account = "v2-" + hashlib.sha256(payload).hexdigest()
    return CredentialLocator(service=CREDENTIAL_SERVICE, account=account)


OWNERSHIP_CREDENTIAL_SERVICE = "sandbox-ownership"
_OWNERSHIP_CAPABILITIES = ("read", "create")


def locator_for_ownership(grant: Grant) -> CredentialLocator:
    """Derive the ownership bootstrap locator from a validated grant.

    The account is ``f"{profile}:{capability}:{authority_digest}"`` in its own
    service namespace, so it never collides with a source-policy locator. The
    grant's complete authority is recomputed first: a reused digest with an
    altered endpoint, project, client or names is refused before any store
    access. No listing or deletion helper exists for this namespace.
    """
    from ..authority import validate_ownership_grant
    try:
        validate_ownership_grant(grant)
    except (TypeError, ValueError, OSError, RecursionError):
        raise SecretBrokerError("authority_mismatch", "secret ownership grant does not match its authority") from None
    profile = getattr(grant, "profile", None)
    capability = getattr(grant, "capability", None)
    digest = getattr(grant, "authority_digest", None)
    if (
        not isinstance(profile, str) or not profile or ":" in profile
        or any(ord(char) < 0x21 or ord(char) > 0x7E for char in profile)
        or capability not in _OWNERSHIP_CAPABILITIES
        or not isinstance(digest, str) or len(digest) != 67
        or not digest.startswith("o1-")
        or any(char not in "0123456789abcdef" for char in digest[3:])
    ):
        raise CredentialStoreError("credential_store_failed")
    return CredentialLocator(
        service=OWNERSHIP_CREDENTIAL_SERVICE,
        account=f"{profile}:{capability}:{digest}",
    )


STORE_CREDENTIAL_SERVICE = "sandbox-store"


def locator_for_store(grant: StoreGrant) -> CredentialLocator:
    """Derive the login locator of a secret store from a recomputed grant (decision 0034)."""
    from sandbox.secrets.stores.models import validate_store_grant
    validate_store_grant(grant)
    return CredentialLocator(
        service=STORE_CREDENTIAL_SERVICE,
        account=f"{grant.store.name}:{grant.capability}:{grant.authority_digest}",
    )


@dataclass(frozen=True, repr=False)
class CredentialHandle:
    """Opaque adapter handle; only the provider authentication boundary reads it."""

    store: "CredentialStore"
    locator: CredentialLocator

    def read(self) -> str:
        return self.store._read(self.locator)

    def get_secret(self, deadline=None) -> bytes:
        """Read the local credential at the authentication boundary.

        The store lookup is synchronous and does not unlock or prompt. `deadline`
        is accepted for provider compatibility; OS-store calls currently expose
        no portable deadline parameter.
        """
        checker = getattr(deadline, "check", None)
        if callable(checker):
            checker()
        value = self.read()
        if callable(checker):
            checker()
        return value.encode("utf-8")

    def __repr__(self) -> str:
        return "<CredentialHandle>"


class CredentialStore(Protocol):
    """Approved local store interface; no listing, export, or delete operation."""

    def status(self, policy: InfisicalSourcePolicy | Mapping[str, object] | object) -> CredentialState:
        ...

    def get(self, policy: InfisicalSourcePolicy | Mapping[str, object] | object) -> CredentialHandle:
        ...

    def put(
        self,
        policy: InfisicalSourcePolicy | Mapping[str, object] | object,
        value: str,
        *,
        intent: Literal["create", "replace"],
    ) -> None:
        ...

    def _read(self, locator: CredentialLocator) -> str:
        ...
