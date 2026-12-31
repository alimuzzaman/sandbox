"""Transport-neutral, audit-first secret inspection and use orchestration."""
from __future__ import annotations

import hmac
import secrets as secure_random
import string
from collections.abc import Callable, Mapping, Sequence

from .audit import SecretAudit
from .formats import SecretFormatError, parse_secret_document, validate_selector
from .models import (
    DEFAULT_SESSION_SECONDS, MAX_SELECTED_KEYS, MAX_VALUE_BYTES, SecretBrokerError,
    UseProfile, success,
)
from .parser import SecretParseError, format_parse_refusal, parse_document
from .policy import fixed_mask, length_bucket, metadata, validate, validate_key
from .runner import refuse_escalation, run_with_secret, run_with_secrets
from .session import run_session, validate_lifetime
from .sources import SourceRegistry
from .organizer import SecretOrganizerConfigError, organize as organize_document
from .writer import load_revision_key, opaque_revision, rewrite_source, update_source


class GHCRStagingCredentialAdapter:
    """Fixed repository-read broker adapter for Feature 050.

    This adapter never returns plaintext.  It issues one ``BrokerLease`` and
    invokes its consume callback for the exact measured staging recipient.
    """

    def __init__(self, resolver, binding, *, recipient: str,
                 credential_reference_revision: str,
                 revision_key: bytes) -> None:
        from sandbox.isolation.credential_binding import CredentialBinding
        if type(binding) is not CredentialBinding:
            raise SecretBrokerError("binding_invalid", "staging credential binding is invalid")
        if not isinstance(recipient, str) or not recipient.startswith(
                ("ghcr-repository-read:", "ghcr-plan-set-read:")):
            raise SecretBrokerError("destination_denied", "staging recipient is invalid")
        if not isinstance(credential_reference_revision, str) or not credential_reference_revision:
            raise SecretBrokerError("binding_invalid", "credential reference revision is invalid")
        if not isinstance(revision_key, bytes) or len(revision_key) != 32:
            raise SecretBrokerError("binding_invalid", "credential revision key is invalid")
        self._resolver = resolver
        self._binding = binding
        self.recipient = recipient
        self.credential_reference_revision = credential_reference_revision
        self._revision_key = revision_key

    @property
    def binding_id(self) -> str:
        return self._binding.binding_id

    @property
    def binding_version(self) -> int:
        return self._binding.version

    def prepare_for_stage(self, *, recipient: str, binding_id: str,
                          binding_version: int):
        if recipient != self.recipient or binding_id != self.binding_id \
                or binding_version != self.binding_version:
            raise SecretBrokerError("binding_invalid", "staging broker authority changed")
        return self._resolver.issue_revision_bound(
            self._binding, expected_revision=self.credential_reference_revision,
            revision_key=self._revision_key)

    def consume_for_stage(self, *, recipient: str, binding_id: str,
                          binding_version: int, consumer: Callable[[bytes], object]):
        return self.prepare_for_stage(recipient=recipient, binding_id=binding_id,
                                      binding_version=binding_version).consume(consumer)


def _bounded_call(callback):
    """Return a result or a newly allocated public error with no traceback chain.

    Secret-bearing parser and subprocess exceptions can retain their complete
    input in attributes even when their rendered message looks harmless.  The
    public error is therefore created here and raised only after this exception
    handler has returned, so neither ``__context__`` nor ``__cause__`` can point
    back to the original exception or its frame locals.
    """
    from sandbox.application.context import ProjectRootNotAllowedError
    try:
        return callback(), None
    except ProjectRootNotAllowedError:
        public = ("project_root_not_allowed", "project context is outside the allowed roots", False,
                  "Run from an allowed project checkout or configure its approved parent in SANDBOX_PROJECT_ROOTS, then retry with the same --project-dir.")
    except SecretBrokerError as exc:
        public = (exc.code, exc.message, exc.retryable, exc.remedy)
    except Exception:
        public = ("operation_failed", "secret operation failed", False, None)
    return None, SecretBrokerError(
        public[0], public[1], retryable=public[2], remedy=public[3],
    )


def generated_value(profile: str) -> str:
    """A new random value of one registered generation profile."""
    if profile != "random-base64url-32-v1":
        raise SecretBrokerError("profile_unknown", "secret generation profile is not registered")
    alphabet = string.ascii_letters + string.digits + "-_"
    return "".join(secure_random.choice(alphabet) for _ in range(43))


def validate_secret_project_context(root):
    from sandbox.application.context import validate_project_root
    _, error = _bounded_call(lambda: validate_project_root(root))
    if error is not None:
        raise error
    return {"ok": True, "operation": "project_context", "allowed": True}


def load_secret_project_descriptor(root):
    from sandbox.application.context import load_project_descriptor
    result, error = _bounded_call(lambda: load_project_descriptor(root))
    if error is not None:
        raise error
    return result


HOSTING_READS_AT_ONCE = 6


class SecretService:
    def __init__(self, registry: SourceRegistry, audit: SecretAudit, *, revision_key_path,
                 use_profiles=None, provider_adapter=None, credential_store=None,
                 hosting_profiles=None, hosting_use_profiles=None):
        self.registry = registry
        self.audit = audit
        self.revision_key_path = revision_key_path
        self.use_profiles = dict(use_profiles or {})
        self.provider_adapter = provider_adapter
        self.credential_store = credential_store
        # Set by the local CLI only (decision 0034): called before a NEW key would go
        # into the machine-wide personal file, and refuses it when a store takes new keys.
        self.new_local_key_guard: Callable[[], None] | None = None
        from types import MappingProxyType
        self.hosting_profiles = MappingProxyType(dict(hosting_profiles or {}))
        self.hosting_use_profiles = MappingProxyType(dict(hosting_use_profiles or {}))

    @staticmethod
    def _field(value, *names, default=None):
        for name in names:
            if isinstance(value, Mapping):
                if name in value:
                    return value[name]
            elif hasattr(value, name):
                return getattr(value, name)
        return default

    @classmethod
    def _source_kind(cls, policy) -> str:
        kind = cls._field(policy, "type", default=None)
        if kind is None:
            kind = cls._field(policy, "kind", default="file")
        if not isinstance(kind, str):
            kind = getattr(kind, "value", None)
        return kind if isinstance(kind, str) else "unknown"

    def _is_provider_source(self, source: str) -> bool:
        kind = self._source_kind(self.registry.policy(source))
        if kind == "file":
            return False
        if kind != "infisical":
            raise SecretBrokerError("provider_unsupported", "registered secret provider is not supported")
        return True

    def _require_infisical(self, policy) -> None:
        if self._source_kind(policy) != "infisical":
            raise SecretBrokerError("provider_unsupported", "registered secret provider is not supported")

    def _provider_key(self, policy) -> str:
        key = self._field(policy, "key")
        if not isinstance(key, str) or not key:
            raise SecretBrokerError("source_invalid", "provider source selector is invalid")
        return key

    def _provider_read(self, policy) -> str:
        """Resolve one item through injected adapters without exposing bootstrap material."""
        if self.provider_adapter is None:
            raise SecretBrokerError("provider_unsupported", "provider source is not available")
        if self.credential_store is None:
            raise SecretBrokerError(
                "credential_backend_unavailable", "approved credential storage is unavailable",
            )
        resolver = getattr(self.provider_adapter, "resolve_exact", None)
        if not callable(resolver):
            raise SecretBrokerError("provider_unsupported", "provider source is not available")
        if getattr(self.provider_adapter, "isolates_credential_store", False) is True:
            raw = resolver(policy, None)
            return self._provider_value(raw)
        # Resolve an opaque, source-specific handle only after _operate has
        # persisted intent. The adapter alone can read the local bootstrap value.
        getter = getattr(self.credential_store, "get", None)
        if not callable(getter):
            raise SecretBrokerError(
                "credential_backend_unavailable", "approved credential storage is unavailable",
            )
        credential = getter(policy)
        raw = resolver(policy, credential)
        return self._provider_value(raw)

    @staticmethod
    def _provider_value(raw) -> str:
        """Validate the one exact value returned by a provider boundary."""
        if isinstance(raw, bytes):
            if len(raw) > MAX_VALUE_BYTES:
                raise SecretBrokerError("response_too_large", "provider value exceeds the supported limit")
            try:
                value = raw.decode("utf-8")
            except UnicodeDecodeError:
                value = None
            if value is None:
                raise SecretBrokerError("response_invalid", "provider value is not supported text")
            return value
        if isinstance(raw, str):
            try:
                size = len(raw.encode("utf-8"))
            except UnicodeEncodeError:
                size = MAX_VALUE_BYTES + 1
            if size > MAX_VALUE_BYTES:
                raise SecretBrokerError("response_too_large", "provider value exceeds the supported limit")
            return raw
        raise SecretBrokerError("response_invalid", "provider response is invalid")

    @staticmethod
    def _safe_status_fields(value, allowed) -> dict:
        """Project adapter status onto a small value-free public field set."""
        result = {}
        for name in allowed:
            item = SecretService._field(value, name)
            if isinstance(item, str) and len(item) <= 256:
                result[name] = item
            elif isinstance(item, bool):
                result[name] = item
            elif name in {"configured_modes", "supported_operations"} and isinstance(item, (list, tuple, set, frozenset)):
                if all(isinstance(entry, str) and len(entry) <= 64 for entry in item):
                    result[name] = sorted(set(item))
        return result

    def _provider_source_info(self, source: str, policy) -> dict:
        modes = self._field(policy, "mcp_modes", "mcpModes", default=()) or ()
        details = {
            "source": source,
            "source_type": self._source_kind(policy),
            "configured_modes": sorted(mode for mode in modes if isinstance(mode, str)),
            "provider_authorization_scope": "configured_project",
            "sandbox_selection_policy": "exact_item",
            "credential_backend": "unknown",
            "credential_state": "unknown",
            "reachability": "unknown",
        }
        combined_status = (
            getattr(self.provider_adapter, "source_status", None)
            if callable(getattr(type(self.provider_adapter), "source_status", None))
            else None
        )
        if self.credential_store is not None and callable(combined_status):
            observed = combined_status(policy)
            credential_state = self._field(observed, "credential_state")
            if credential_state in {
                "unknown", "missing", "locked", "unavailable", "present", "failed",
            }:
                details["credential_state"] = credential_state
            credential_backend = self._field(observed, "credential_backend")
            if credential_backend in {
                "macos_keychain", "linux_secret_service", "injected", "unknown",
            }:
                details["credential_backend"] = credential_backend
            state = self._field(observed, "state")
            if isinstance(state, str) and len(state) <= 64:
                details["provider_state"] = state
            reachable = self._field(observed, "endpoint_reachable")
            details["reachability"] = (
                "reachable" if reachable is True else
                "unreachable" if reachable is False else "unknown"
            )
            error_code = self._field(observed, "error_code")
            if isinstance(error_code, str) and len(error_code) <= 64:
                details["provider_error_code"] = error_code
            return details
        if self.credential_store is not None:
            inspector = getattr(self.credential_store, "status", None)
            if callable(inspector):
                state = inspector(policy)
                state = getattr(state, "value", state)
                if isinstance(state, str) and state in {
                    "unknown", "missing", "locked", "unavailable", "present", "failed",
                }:
                    details["credential_state"] = state
                store_name = type(self.credential_store).__name__
                details["credential_backend"] = {
                    "MacOSKeychainCredentialStore": "macos_keychain",
                    "LinuxSecretServiceCredentialStore": "linux_secret_service",
                }.get(store_name, "injected")
        if self.provider_adapter is None:
            details["provider_state"] = "unsupported"
        else:
            status = getattr(self.provider_adapter, "status", None)
            if callable(status):
                observed = status(policy)
                state = self._field(observed, "state")
                if isinstance(state, str) and len(state) <= 64:
                    details["provider_state"] = state
                reachable = self._field(observed, "endpoint_reachable")
                details["reachability"] = (
                    "reachable" if reachable is True else
                    "unreachable" if reachable is False else "unknown"
                )
                error_code = self._field(observed, "error_code")
                if isinstance(error_code, str) and len(error_code) <= 64:
                    details["provider_error_code"] = error_code
        return details

    def _store_provider_credential(self, policy, value: str, intent: str) -> None:
        store = self.credential_store
        if store is None:
            raise SecretBrokerError(
                "credential_backend_unavailable", "approved credential storage is unavailable",
            )
        put = getattr(store, "put", None)
        if callable(put):
            put(policy, value, intent=intent)
            return
        method = getattr(store, "create" if intent == "create" else "replace", None)
        if callable(method):
            method(policy, value)
            return
        raise SecretBrokerError(
            "credential_backend_unavailable", "approved credential storage is unavailable",
        )

    def _authorize(self, source: str, mode: str, surface: str) -> None:
        policy = self.registry.policy(source)
        modes = self._field(policy, "mcp_modes", "mcpModes", default=()) or ()
        if surface == "mcp" and mode not in modes:
            raise SecretBrokerError("source_mode_denied", "secret source mode is not authorized for MCP")

    def _document(self, source: str):
        safe = self.registry.read(source)
        try:
            document = (
                parse_document(safe.content)
                if safe.policy.format == "dotenv"
                else parse_secret_document(safe.content, safe.policy.format)
            )
            return safe, document
        except (SecretParseError, SecretFormatError) as exc:
            code = "duplicate_key" if exc.code == "duplicate_key" else "syntax_unsupported"
            raise SecretBrokerError(
                code,
                format_parse_refusal(exc, "registered secret source could not be parsed safely"),
            ) from None

    def _validate_source_key(self, source: str, key: str) -> str:
        policy = self.registry.policy(source)
        if self._source_kind(policy) == "infisical":
            if key != self._provider_key(policy):
                raise SecretBrokerError("selection_invalid", "provider selector must match the registered item")
            return key
        if self._source_kind(policy) != "file":
            raise SecretBrokerError("provider_unsupported", "registered secret provider is not supported")
        if getattr(policy, "format", "dotenv") == "dotenv":
            return validate_key(key)
        try:
            return validate_selector(key)
        except SecretFormatError:
            raise SecretBrokerError("key_invalid", "secret key selector is invalid") from None

    @staticmethod
    def _entry_value(record) -> str:
        if record.value is None:
            raise SecretBrokerError("value_unavailable", "secret value is not available for this format")
        return record.value

    @staticmethod
    def _entry_metadata(key: str, record, *, exact_length: bool) -> dict:
        if exact_length and not getattr(record, "allow_exact_length", True):
            raise SecretBrokerError(
                "exact_length_denied", "exact length is not available for this secret format",
            )
        value = getattr(record, "value", None)
        if value is None:
            size = getattr(record, "byte_length", 0) or 0
            return {
                "key": key, "state": "present",
                "kind": getattr(record, "kind_hint", None) or "binary",
                "length_bucket": length_bucket(size),
            }
        result = metadata(key, value, exact_length=exact_length)
        hint = getattr(record, "kind_hint", None)
        if hint:
            result["kind"] = hint
        return result

    def _operate(self, operation, source, keys, surface, callback, *, profile=None,
                 input_channel=None, destination=None):
        # Only copy names a destination; other events keep their exact shape.
        extra = {} if destination is None else {"destination": destination}
        correlation, failure = _bounded_call(lambda: self.audit.intent(
            operation, source, list(keys), surface=surface,
            profile=profile, input_channel=input_channel, **extra,
        ))
        if failure is not None:
            raise failure

        result, failure = _bounded_call(lambda: callback(correlation))
        if failure is not None:
            decision = "refused" if failure.code != "operation_failed" else "failed"
            _, audit_failure = _bounded_call(lambda: self.audit.outcome(
                correlation, operation, source, list(keys), surface=surface,
                decision=decision, reason_code=failure.code, profile=profile,
                input_channel=input_channel, **extra,
            ))
            if audit_failure is not None:
                raise audit_failure
            raise failure
        revision = result.get("revision") if isinstance(result, dict) else None
        count = result.get("count") if isinstance(result, dict) else None
        # A session ends successfully for one of several bounded reasons; the
        # outcome carries it in the existing reason_code field.
        success_reason = result.get("reason_code") if isinstance(result, dict) else None
        # A check that ran and found a problem answers ``ok: false`` without raising.
        decision = ("failed" if isinstance(result, dict) and result.get("ok") is False
                    else "succeeded")
        _, failure = _bounded_call(lambda: self.audit.outcome(
            correlation, operation, source, list(keys), surface=surface,
            decision=decision, reason_code=success_reason, profile=profile,
            revision=revision, count=count, input_channel=input_channel, **extra,
        ))
        if failure is not None:
            raise failure
        return result

    def inspect(self, source: str, *, keys: Sequence[str] | None = None,
                mode: str = "keys", exact_length: bool = False, surface: str = "cli") -> dict:
        selected = tuple(keys or ())
        policy = self.registry.policy(source)
        provider = self._source_kind(policy) != "file"
        if provider:
            self._require_infisical(policy)
        if len(selected) > MAX_SELECTED_KEYS:
            raise SecretBrokerError("selection_too_large", "too many secret keys were selected")
        for key in selected:
            self._validate_source_key(source, key)
        if mode not in {"keys", "metadata", "masked"}:
            raise SecretBrokerError("mode_invalid", "secret inspection mode is invalid")
        if exact_length and (mode != "metadata" or len(selected) != 1):
            raise SecretBrokerError("mode_requires_one_key", "exact length requires one metadata key")
        if mode == "masked" and len(selected) != 1:
            raise SecretBrokerError("mode_requires_one_key", "masked inspection requires exactly one key")
        if provider:
            exact_key = self._provider_key(policy)
            if selected and any(key != exact_key for key in selected):
                raise SecretBrokerError("selection_invalid", "provider selector must match the registered item")
            if mode == "masked":
                raise SecretBrokerError("mode_invalid", "provider sources do not support masked inspection")
            if exact_length:
                raise SecretBrokerError(
                    "exact_length_denied",
                    "provider sources do not disclose exact secret lengths",
                )
            if mode != "keys" and not selected:
                selected = (exact_key,)
            if mode != "keys" and (len(selected) != 1 or selected[0] != exact_key):
                raise SecretBrokerError("mode_requires_one_key", "provider inspection requires its exact item")
        def perform(correlation):
            self._authorize(source, mode, surface)
            if provider:
                exact_key = self._provider_key(policy)
                if mode == "keys":
                    return success("keys", source=source, source_type=self._source_kind(policy),
                                   keys=[exact_key], count=1, correlation_id=correlation)
                value = self._provider_read(policy)
                entry = metadata(exact_key, value, exact_length=exact_length)
                return success("metadata", source=source, source_type=self._source_kind(policy),
                               entries=[entry], count=1, correlation_id=correlation)
            safe, document = self._document(source)
            if mode == "keys":
                names = sorted(document.entries)
                if selected:
                    names = [key for key in selected if key in document.entries]
                return success("keys", source=source, keys=names, count=len(names), correlation_id=correlation)
            entries = []
            for key in selected or tuple(sorted(document.entries)):
                record = document.entries.get(key)
                if record is None:
                    entries.append({"key": key, "state": "missing"})
                elif mode == "metadata":
                    entries.append(self._entry_metadata(key, record, exact_length=exact_length))
                else:
                    if not getattr(record, "allow_mask", True):
                        raise SecretBrokerError(
                            "mask_denied", "masking is not available for this secret format",
                        )
                    entries.append(fixed_mask(key, self._entry_value(record)))
            return success(mode, source=source, entries=entries, count=len(entries),
                           correlation_id=correlation,
                           revision=opaque_revision(load_revision_key(self.revision_key_path), safe.content))
        return self._operate(mode, source, selected, surface, perform)

    def source_info(self, source: str, *, exact_size: bool = False,
                    surface: str = "cli") -> dict:
        if exact_size and surface != "cli":
            raise SecretBrokerError(
                "exact_size_denied", "exact source size is available only to the local CLI",
            )

        def perform(correlation):
            self._authorize(source, "source_info", surface)
            policy = self.registry.policy(source)
            if self._source_kind(policy) != "file":
                self._require_infisical(policy)
                if exact_size:
                    raise SecretBrokerError(
                        "exact_size_denied", "exact source size is unavailable for provider sources",
                    )
                details = self._provider_source_info(source, policy)
                return success("source_info", **details, correlation_id=correlation)
            details = self.registry.probe(source, exact_size=exact_size)
            return success("source_info", **details, correlation_id=correlation)

        return self._operate("source_info", source, (), surface, perform)

    def validate(self, source: str, key: str, profile: str, *, surface: str = "cli") -> dict:
        self._validate_source_key(source, key)
        def perform(correlation):
            self._authorize(source, "validate", surface)
            policy = self.registry.policy(source)
            if self._source_kind(policy) != "file":
                self._require_infisical(policy)
                value = self._provider_read(policy)
                return success("validate", source=source, source_type=self._source_kind(policy),
                               validation=validate(profile, key, value),
                               correlation_id=correlation)
            _, document = self._document(source)
            record = document.entries.get(key)
            if record is None:
                raise SecretBrokerError("key_missing", "secret key does not exist")
            return success("validate", source=source, validation=validate(
                profile, key, self._entry_value(record),
            ),
                           correlation_id=correlation)
        return self._operate("validate", source, (key,), surface, perform, profile=profile)

    def run(self, source: str, key: str, argv: Sequence[str], *, destination: str,
            timeout_seconds: int = 300, max_output_bytes: int = 1_048_576,
            surface: str = "cli") -> dict:
        return self.run_many(
            source, ((key, destination),), argv,
            timeout_seconds=timeout_seconds, max_output_bytes=max_output_bytes,
            surface=surface,
        )

    def _normalize_bindings(self, source: str, bindings: Sequence[tuple[str, str]]
                            ) -> tuple[list[tuple[str, str]], tuple[str, ...]]:
        """Validate key/destination pairs before any audit intent or read."""
        if not isinstance(bindings, (list, tuple)) or not bindings:
            raise SecretBrokerError("selection_invalid", "at least one secret binding is required")
        if len(bindings) > MAX_SELECTED_KEYS:
            raise SecretBrokerError("selection_too_large", "too many secret keys were selected")
        from .policy import validate_destination
        normalized: list[tuple[str, str]] = []
        destinations: set[str] = set()
        for binding in bindings:
            if not isinstance(binding, (list, tuple)) or len(binding) != 2:
                raise SecretBrokerError("selection_invalid", "secret bindings must pair a key with a destination")
            key, destination = binding
            self._validate_source_key(source, key)
            if not isinstance(destination, str):
                raise SecretBrokerError("destination_denied", "secret destination is invalid")
            validate_destination(destination)
            if destination in destinations:
                raise SecretBrokerError("destination_denied", "secret destinations must be unique")
            destinations.add(destination)
            normalized.append((key, destination))
        keys = tuple(key for key, _destination in normalized)
        if len(set(keys)) != len(keys):
            raise SecretBrokerError("selection_invalid", "secret keys must be unique")
        return normalized, keys

    def _binding_values(self, source: str, normalized) -> dict[str, str]:
        _, document = self._document(source)
        values = {}
        for key, destination in normalized:
            record = document.entries.get(key)
            if record is None:
                raise SecretBrokerError("key_missing", "secret key does not exist")
            values[destination] = self._entry_value(record)
        return values

    @staticmethod
    def _key_fields(keys: tuple[str, ...]) -> dict:
        return {"key": keys[0]} if len(keys) == 1 else {"keys": list(keys)}

    def run_many(self, source: str, bindings: Sequence[tuple[str, str]],
                 argv: Sequence[str], *, timeout_seconds: int = 300,
                 max_output_bytes: int = 1_048_576, surface: str = "cli") -> dict:
        normalized, keys = self._normalize_bindings(source, bindings)
        if self._is_provider_source(source):
            raise SecretBrokerError(
                "command_denied", "provider secrets require a registered fixed use profile",
            )
        if surface != "cli":
            raise SecretBrokerError("command_denied", "arbitrary secret commands are local CLI only")
        refuse_escalation(argv)

        def perform(correlation):
            values = self._binding_values(source, normalized)
            result = run_with_secrets(
                argv, secrets=values, timeout_seconds=timeout_seconds,
                max_output_bytes=max_output_bytes,
            )
            return success("run", source=source, result=result.as_dict(),
                           correlation_id=correlation, **self._key_fields(keys))
        return self._operate("use", source, keys, surface, perform)

    def run_session(self, source: str, bindings: Sequence[tuple[str, str]],
                    argv: Sequence[str], *, lifetime_seconds: int = DEFAULT_SESSION_SECONDS,
                    signals=None, display: Callable[[bytes], None],
                    on_start: Callable[[float], None] | None = None,
                    surface: str = "cli") -> dict:
        """Operator-only supervised session (spec 059); local CLI only.

        Every argument refusal happens before audit intent and before any
        read. The outcome is ``succeeded`` with the end reason as its
        ``reason_code``; output is displayed live and never returned.
        """
        normalized, keys = self._normalize_bindings(source, bindings)
        if self._is_provider_source(source):
            raise SecretBrokerError(
                "command_denied", "provider secrets do not support arbitrary sessions",
            )
        if surface != "cli":
            raise SecretBrokerError("command_denied", "secret sessions are local CLI only")
        validate_lifetime(lifetime_seconds)
        refuse_escalation(argv)

        def perform(correlation):
            values = self._binding_values(source, normalized)
            result = run_session(
                argv, secrets=values, lifetime_seconds=lifetime_seconds,
                signals=signals, display=display, on_start=on_start,
            )
            return success("run_session", source=source, result=result.as_dict(),
                           correlation_id=correlation, reason_code=result.end_reason,
                           **self._key_fields(keys))
        return self._operate("use_session", source, keys, surface, perform)

    def _hosting_snapshot(self, source, keys, *, expected_revision, consumer=None,
                          profile_name, expected_registration=None, surface="hosting"):
        """Trusted composition only: audit, resolve once, compare, borrow, discard.

        Preflight returns a PRIVATE revision and names/status only. Consumption
        passes values exclusively to a fixed manifest consumer. No subprocess,
        generic use-profile or escalation behavior is changed. The caller must
        hold the service-owned current target fence throughout this invocation.
        """
        keys = tuple(keys)
        if len(keys) > MAX_SELECTED_KEYS or len(set(keys)) != len(keys):
            raise SecretBrokerError("selection_invalid", "hosting selection is invalid")
        for key in keys:
            self._validate_source_key(source, key)
        profile = self.hosting_profiles.get(profile_name)
        if (profile is None or profile.source != source
                or not set(keys) <= {item.source_key for item in profile.mappings if item.kind == "provider"}):
            raise SecretBrokerError("hosting_profile_denied", "hosting source selection is not registered")

        def perform(correlation):
            # Dedicated fixed-consumer hosting authority comes from genuine
            # actor/intent admission and the registered hosting profile. Generic
            # MCP key/export grants are not per-operator hosting permissions.
            # Existing MCP secret methods still enforce their original modes.
            self._authorize(source, "use" if consumer is not None else "keys", surface)
            policy = self.registry.policy(source)
            import hashlib
            import json
            # NONSECRET registration metadata only. Paths remain private.
            descriptor = {name: str(self._field(policy, name)) for name in (
                "alias", "scope", "type", "kind", "path", "format", "endpoint",
                "projectId", "environment", "key", "clientId", "authorityDigest", "timeoutSeconds")}
            descriptor["modes"] = sorted(self._field(policy, "mcp_modes", "mcpModes", default=()) or ())
            registration = hashlib.sha256(json.dumps(descriptor, sort_keys=True,
                separators=(",", ":")).encode("utf-8")).hexdigest()
            if expected_registration is not None and registration != expected_registration:
                raise SecretBrokerError("source_changed", "hosting source registration changed")
            values = {}
            try:
                if self._source_kind(policy) == "file":
                    safe, document = self._document(source)
                    revision = opaque_revision(load_revision_key(self.revision_key_path), safe.content)
                    names = tuple((key, "missing" if key not in document.entries else
                                   "unavailable" if document.entries[key].value is None else
                                   "present" if document.entries[key].value else "missing") for key in keys)
                    if consumer is not None:
                        for key, status in names:
                            if status == "present":
                                values[key] = self._entry_value(document.entries[key])
                else:
                    self._require_infisical(policy)
                    exact_key = self._provider_key(policy)
                    if any(key != exact_key for key in keys):
                        raise SecretBrokerError("selection_invalid", "hosting selection is invalid")
                    value = self._provider_read(policy)
                    revision = opaque_revision(load_revision_key(self.revision_key_path), value.encode("utf-8"))
                    names = tuple((key, "present" if value else "missing") for key in keys)
                    if consumer is not None and value:
                        values[exact_key] = value
                if not hmac.compare_digest(revision, expected_revision):
                    raise SecretBrokerError("source_changed", "hosting source revision changed")
                if consumer is None:
                    return {"revision": revision, "names": names, "registration": registration}
                if any(status != "present" for _, status in names):
                    raise SecretBrokerError("key_missing", "hosting provider key is missing")
                # Consumer failure data, including SecretBrokerError text/codes,
                # never crosses this narrower boundary. Only these literals do.
                result, failure = _bounded_call(lambda: consumer(values))
                if failure is not None or type(result) is not str or result not in (
                        "succeeded", "failed", "effects_unknown"):
                    return {"code": "effects_unknown", "reason_code": "effects_unknown"}
                return {"code": result, "reason_code": result}
            finally:
                values.clear()
        # Outer safe boundary also replaces adapter messages/codes. Audit sees
        # only service-generated fixed outcomes; no exception/body is returned.
        result, failure = _bounded_call(lambda: self._operate(
            "hosting_use" if consumer is not None else "hosting_preflight", source, keys,
            surface, perform, profile=profile_name))
        if failure is not None:
            code = "source_changed" if failure.code == "source_changed" else "credential_source_unavailable"
            raise SecretBrokerError(code, "hosting source is unavailable")
        return result

    def resolve_hosting_items(self, selections, *, project: str, environment: str,
                              repository: str = "", repository_required: bool = False) -> dict[str, str]:
        """Return exact items to the trusted hosting resolver through this internal port.

        ``repository`` is the Git origin of the checkout. A profile that names one
        works only there; ``repository_required`` refuses a profile that names none.
        """
        from .models import SecretOutcomeCode

        approved = []
        for reference, profile_name, destination in selections:
            profile = self.hosting_use_profiles.get(profile_name)
            if (profile is None or (profile.project, profile.environment, profile.destination)
                    != (project, environment, destination)):
                raise SecretBrokerError("hosting_profile_denied", "hosting use profile does not match the target")
            if (repository_required or profile.repository) and (profile.repository or None) != repository:
                raise SecretBrokerError("hosting_repository_denied", "hosting use profile does not allow this repository")
            policy = self.registry.policy(profile.source)
            self._require_infisical(policy)
            if profile.key != self._provider_key(policy):
                raise SecretBrokerError("hosting_profile_denied", "hosting use profile does not match its source")
            approved.append((reference, profile_name, profile, policy))

        safe_codes = {code.value for code in SecretOutcomeCode}

        def read(policy):
            value, failure = _bounded_call(lambda: self._provider_read(policy))
            if failure is not None:
                code = failure.code if failure.code in safe_codes else "operation_failed"
                raise SecretBrokerError(code, "registered hosting item could not be read")
            if not value:
                raise SecretBrokerError("item_unavailable", "registered hosting item is empty")
            # The private hosting env-file is consumed by Compose and the
            # existing shell-compatible parser. Use their common literal subset.
            if any(ord(char) < 32 or ord(char) == 127 or char in "'\\" for char in value):
                raise SecretBrokerError("response_invalid", "registered hosting item is not supported text")
            return value

        # Each read is its own child process and login, and takes seconds on a slow link.
        import threading
        from concurrent.futures import ThreadPoolExecutor
        failed = threading.Event()

        def use(profile_name, profile, policy):
            if failed.is_set():
                return None
            try:
                return self._operate(
                    "hosting_item_use", profile.source, (profile.key,), "hosting",
                    lambda _correlation: read(policy), profile=profile_name,
                )
            except BaseException:
                failed.set()
                raise

        with ThreadPoolExecutor(max_workers=HOSTING_READS_AT_ONCE) as pool:
            reads = [(reference, pool.submit(use, *item)) for reference, *item in approved]
        # A read that was not started has no value, but then another one raises here.
        return {reference: item.result() for reference, item in reads}

    def use_profile(self, profile_name: str, *, surface: str = "mcp") -> dict:
        if profile_name in self.hosting_use_profiles:
            raise SecretBrokerError("profile_denied", "this use profile is restricted to its hosting target")
        profile = self.use_profiles.get(profile_name)
        if profile is None:
            raise SecretBrokerError("profile_unknown", "secret use profile is not registered")
        policy = self.registry.policy(profile.source)
        # Refuse privilege-escalating consumers for every source before audit
        # or any secret, credential-store, provider, or subprocess access.
        refuse_escalation(profile.argv)
        def perform(correlation):
            if surface == "mcp":
                if not profile.mcp:
                    raise SecretBrokerError("profile_denied", "secret use profile is not authorized for MCP")
                self._authorize(profile.source, "use", surface)
            if self._source_kind(policy) != "file":
                self._require_infisical(policy)
                exact_key = self._provider_key(policy)
                if profile.key != exact_key:
                    raise SecretBrokerError(
                        "selection_invalid", "use profile does not match the registered provider item",
                    )
                value = self._provider_read(policy)
                result = run_with_secret(
                    profile.argv, destination=profile.destination, value=value,
                    timeout_seconds=profile.timeout_seconds,
                    max_output_bytes=profile.max_output_bytes,
                )
                return success("use", source=profile.source, source_type=self._source_kind(policy),
                               profile=profile_name, result=result.as_dict(),
                               correlation_id=correlation)
            _, document = self._document(profile.source)
            record = document.entries.get(profile.key)
            if record is None:
                raise SecretBrokerError("key_missing", "secret key does not exist")
            result = run_with_secret(
                profile.argv, destination=profile.destination, value=self._entry_value(record),
                                     timeout_seconds=profile.timeout_seconds,
                                     max_output_bytes=profile.max_output_bytes)
            return success("use", source=profile.source, profile=profile_name,
                           result=result.as_dict(), correlation_id=correlation)
        return self._operate("use", profile.source, (profile.key,), surface, perform, profile=profile_name)

    def _guard_new_local_key(self, source: str, key: str, intent: str) -> None:
        if self.new_local_key_guard is None or source != "personal" or intent == "replace":
            return
        _, document = self._document(source)
        if key not in document.entries:
            self.new_local_key_guard()

    def set(self, source: str, key: str, value: str, *, intent="either",
            expected_revision=None, validation_profile=None, input_channel="tty",
            surface="cli", skip_unchanged: bool = False) -> dict:
        if self._is_provider_source(source):
            raise SecretBrokerError(
                "update_denied", "provider sources do not accept secret-value updates",
            )
        self._validate_source_key(source, key)
        if surface != "cli":
            raise SecretBrokerError("update_denied", "secret updates require the local CLI")
        if not isinstance(value, str) or not value:
            raise SecretBrokerError("input_invalid", "secret input must be non-empty text")
        def perform(correlation):
            if self.registry.policy(source).format != "dotenv":
                raise SecretBrokerError(
                    "update_unsupported", "secret updates are not supported for this format",
                )
            self._guard_new_local_key(source, key, intent)
            if validation_profile:
                checked = validate(validation_profile, key, value)
                if checked["syntax"] != "pass":
                    raise SecretBrokerError("shape_failed", "secret input failed the requested profile")
            else:
                checked = None
            safe = self.registry.read(source)
            action, revision = update_source(
                safe, key=key, value=value, revision_key=load_revision_key(self.revision_key_path),
                intent=intent, expected_revision=expected_revision,
                skip_unchanged=skip_unchanged,
            )
            return success("set", source=source, key=key, action=action, revision=revision,
                           validation=checked, correlation_id=correlation)
        return self._operate("set", source, (key,), surface, perform,
                             profile=validation_profile, input_channel=input_channel)

    def set_provider_credential(self, source: str, value: str, *, intent: str,
                                input_channel: str = "tty", surface: str = "cli") -> dict:
        """Place one controller-local provider credential after durable intent."""
        if surface != "cli":
            raise SecretBrokerError(
                "credential_write_denied", "provider credentials require the local CLI",
            )
        if intent not in {"create", "replace"}:
            raise SecretBrokerError(
                "credential_intent_required", "provider credential placement requires create or replace intent",
            )
        policy = self.registry.policy(source)
        if self._source_kind(policy) == "file":
            raise SecretBrokerError(
                "credential_source_invalid", "credential placement requires a provider source",
            )
        self._require_infisical(policy)
        key = self._provider_key(policy)

        def perform(correlation):
            if not isinstance(value, str) or not value:
                raise SecretBrokerError("input_invalid", "provider credential must be non-empty text")
            try:
                size = len(value.encode("utf-8"))
            except UnicodeEncodeError:
                size = MAX_VALUE_BYTES + 1
            if size > MAX_VALUE_BYTES:
                raise SecretBrokerError("input_invalid", "provider credential exceeds the supported limit")
            self._store_provider_credential(policy, value, intent)
            return success("credential_set", source=source, source_type=self._source_kind(policy),
                           action=intent, correlation_id=correlation)

        return self._operate("credential_set", source, (key,), surface, perform,
                             input_channel=input_channel)

    def organize(self, source: str, *, apply: bool = False, expected_revision=None,
                 surface: str = "cli") -> dict:
        """Group one dotenv source into documented sections without reading values."""
        if self._is_provider_source(source):
            raise SecretBrokerError("organize_denied", "provider sources cannot be organized")
        if surface != "cli":
            raise SecretBrokerError("organize_denied", "secret organization requires the local CLI")

        def perform(correlation):
            if self.registry.policy(source).format != "dotenv":
                raise SecretBrokerError(
                    "organize_unsupported", "secret organization supports dotenv sources only",
                )
            safe, document = self._document(source)
            try:
                report = organize_document(document)
            except SecretOrganizerConfigError as exc:
                raise SecretBrokerError(
                    "organizer_config_invalid", str(exc),
                    remedy="fix secret_organizer in $SANDBOX_HOME/sandbox.local.yml",
                ) from None
            except SecretParseError as exc:
                code = exc.code if exc.code in {"mixed_newlines", "round_trip_failed"} else "syntax_unsupported"
                raise SecretBrokerError(
                    code,
                    format_parse_refusal(exc, "secret source could not be organized safely"),
                ) from None
            revision_key = load_revision_key(self.revision_key_path)
            revision = opaque_revision(revision_key, safe.content)
            if apply and report.changed:
                revision = rewrite_source(safe, report.content, revision_key=revision_key,
                                          expected_revision=expected_revision)
            return success("organize", source=source, applied=bool(apply and report.changed),
                           changed=report.changed, count=report.count,
                           groups=[{"title": title, "keys": keys} for title, keys in report.groups],
                           revision=revision, correlation_id=correlation)

        return self._operate("organize", source, (), surface, perform)

    def copy_reference(self, source: str, key: str, reference_source: str,
                       reference_key: str, **kwargs) -> dict:
        if self._is_provider_source(source) or self._is_provider_source(reference_source):
            raise SecretBrokerError(
                "update_denied", "provider sources do not support secret copying",
            )
        self._validate_source_key(source, key)
        self._validate_source_key(reference_source, reference_key)
        if reference_source == source and reference_key == key:
            raise SecretBrokerError("input_invalid", "secret reference cannot target itself")
        if kwargs.get("surface", "cli") != "cli":
            raise SecretBrokerError("update_denied", "secret updates require the local CLI")
        intent = kwargs.get("intent", "either")
        expected_revision = kwargs.get("expected_revision")
        validation_profile = kwargs.get("validation_profile")
        skip_unchanged = bool(kwargs.get("skip_unchanged", False))
        def perform(correlation):
            if self.registry.policy(source).format != "dotenv":
                raise SecretBrokerError(
                    "update_unsupported", "secret updates are not supported for this format",
                )
            self._guard_new_local_key(source, key, intent)
            _, reference_document = self._document(reference_source)
            record = reference_document.entries.get(reference_key)
            if record is None:
                raise SecretBrokerError("key_missing", "referenced secret key does not exist")
            checked = validate(
                validation_profile, key, self._entry_value(record),
            ) if validation_profile else None
            if checked is not None and checked["syntax"] != "pass":
                raise SecretBrokerError("shape_failed", "referenced secret failed the requested profile")
            safe = self.registry.read(source)
            action, revision = update_source(
                safe, key=key, value=self._entry_value(record),
                revision_key=load_revision_key(self.revision_key_path), intent=intent,
                expected_revision=expected_revision, skip_unchanged=skip_unchanged,
            )
            return success("set", source=source, key=key, action=action, revision=revision,
                           validation=checked, correlation_id=correlation)
        return self._operate("set", source, (key,), "cli", perform,
                             profile=validation_profile, input_channel="reference")

    def unset(self, source: str, key: str, *, expected_revision=None,
              surface: str = "cli") -> dict:
        """Remove one dotenv assignment without reading out any value (spec 073).

        A missing key refuses with ``key_missing``; a rerun after success
        therefore refuses and leaves the source untouched.
        """
        if self._is_provider_source(source):
            raise SecretBrokerError(
                "update_denied", "provider sources do not accept secret-value updates",
            )
        self._validate_source_key(source, key)
        if surface != "cli":
            raise SecretBrokerError("update_denied", "secret updates require the local CLI")

        def perform(correlation):
            import time
            from .ownership.continuity import capture
            from .writer import remove_keys
            if self.registry.policy(source).format != "dotenv":
                raise SecretBrokerError(
                    "update_unsupported", "secret updates are not supported for this format",
                )
            safe, info = self.registry.read_with_stat(source)
            revision_key = load_revision_key(self.revision_key_path)
            current = opaque_revision(revision_key, safe.content)
            if expected_revision is not None and not (
                    isinstance(expected_revision, str) and expected_revision.isascii()
                    and hmac.compare_digest(expected_revision, current)):
                raise SecretBrokerError("revision_conflict", "secret source revision no longer matches")
            try:
                document = parse_document(safe.content)
            except SecretParseError as exc:
                code = "duplicate_key" if exc.code == "duplicate_key" else "syntax_unsupported"
                raise SecretBrokerError(
                    code,
                    format_parse_refusal(exc, "secret source syntax cannot be updated"),
                ) from None
            if key not in document.entries:
                raise SecretBrokerError("key_missing", "secret key does not exist")
            expected = capture(source, info, document.entries, now_ns=time.time_ns())
            if not expected.reliable:
                raise SecretBrokerError(
                    "continuity_unreliable", "secret source metadata cannot prove continuity",
                )
            try:
                # remove_keys refuses symlinked parents; the read above already
                # followed them, and continuity (dev/ino) binds the same file.
                import os
                path = safe.policy.path
                remove_keys(type(path)(os.path.realpath(path.parent)) / path.name,
                            (key,), expected=expected)
            except SecretBrokerError as exc:
                mapped = {
                    "source_changed": ("revision_conflict", "secret source changed before update"),
                    "cleanup_ineligible": ("key_missing", "secret key does not exist"),
                    "source_unsupported": ("syntax_unsupported", "secret source syntax cannot be updated"),
                    "journal_locked": ("journal_locked", "secret source update lock is held"),
                }.get(exc.code)
                if mapped is None:
                    raise
                failure = SecretBrokerError(mapped[0], mapped[1], retryable=exc.retryable)
            else:
                failure = None
            if failure is not None:
                raise failure
            remaining = b"".join(record.raw for record in document.records
                                 if getattr(record, "key", None) != key)
            return success("unset", source=source, key=key, action="removed",
                           revision=opaque_revision(revision_key, remaining),
                           correlation_id=correlation)

        return self._operate("unset", source, (key,), surface, perform)

    def copy_to_remote(self, source: str, key: str, request, sink, *,
                       surface: str = "cli", expected_revision: str | None = None) -> dict:
        """Hand one local value to a remote broker's own ``set`` (spec 073).

        Every argument refusal precedes audit intent and any read. The value
        goes only to ``sink.put``; neither the payload nor audit carries it.
        """
        from .remote_copy import COPY_ACTIONS, RemoteSetRequest
        if self._is_provider_source(source):
            raise SecretBrokerError(
                "update_denied", "provider sources do not support secret copying",
            )
        self._validate_source_key(source, key)
        if surface != "cli":
            raise SecretBrokerError("update_denied", "secret copying requires the local CLI")
        if not isinstance(request, RemoteSetRequest):
            raise SecretBrokerError("input_invalid", "remote secret request is invalid")
        if not callable(getattr(sink, "put", None)):
            raise SecretBrokerError("input_invalid", "remote secret sink is invalid")
        if expected_revision is not None and (
                not isinstance(expected_revision, str) or not expected_revision.isascii()
                or len(expected_revision) != 35 or not expected_revision.startswith("r1_")
                or any(c not in "0123456789abcdef" for c in expected_revision[3:])):
            raise SecretBrokerError("input_invalid", "source revision is invalid")

        def perform(correlation):
            safe, document = self._document(source)
            if expected_revision is not None:
                current = opaque_revision(load_revision_key(self.revision_key_path), safe.content)
                if not hmac.compare_digest(expected_revision, current):
                    raise SecretBrokerError("revision_conflict", "source revision no longer matches")
            record = document.entries.get(key)
            if record is None:
                raise SecretBrokerError("key_missing", "secret key does not exist")
            value = self._entry_value(record)
            try:
                size = len(value.encode("utf-8"))
            except UnicodeEncodeError:
                size = MAX_VALUE_BYTES + 1
            if not value or size > MAX_VALUE_BYTES or any(
                    character in value for character in "\r\n\x00"):
                raise SecretBrokerError(
                    "input_invalid", "secret value cannot travel as one stdin line",
                )
            result = sink.put(request, value)
            action = getattr(result, "action", None)
            if action not in COPY_ACTIONS:
                raise SecretBrokerError("remote_failed", "the remote secret update answer is invalid")
            return success("copy", source=source, key=key, remote=request.remote,
                           target_source=request.target_source, target_key=request.target_key,
                           action=action, remote_revision=getattr(result, "revision", None),
                           reason_code=action, correlation_id=correlation)

        return self._operate("copy", source, (key,), surface, perform,
                             input_channel="remote_stdin", destination=request.destination)

    @staticmethod
    def _single_line(value: str) -> None:
        try:
            size = len(value.encode("utf-8"))
        except UnicodeEncodeError:
            size = MAX_VALUE_BYTES + 1
        if not value or size > MAX_VALUE_BYTES or any(
                character in value for character in "\r\n\x00"):
            raise SecretBrokerError(
                "input_invalid", "secret value cannot travel as one line",
            )

    def _owner_registration(self) -> bool:
        """True when the sources come from $SANDBOX_HOME's own config, not a project's."""
        from pathlib import Path
        from sandbox.core._paths import BASE
        try:
            return Path(self.registry.project_root).resolve() == Path(BASE).resolve()
        except (AttributeError, OSError):
            return False

    def egress(self, source: str, key: str, nonce: bytes, writer: Callable[[str, str], None], *,
               surface: str = "cli") -> dict:
        """Hand one owner-granted value to the controller's ``copy --from-remote``.

        Refuses unless the registered dotenv source lists ``key`` in its
        ``egressKeys`` grant. ``writer(value, fingerprint)`` is the only place
        the value goes; the returned payload and audit carry names only.
        """
        from .remote_copy import EGRESS_NONCE_BYTES, egress_fingerprint
        if self._is_provider_source(source):
            raise SecretBrokerError("egress_denied", "provider sources do not support egress")
        if source == "personal":
            raise SecretBrokerError("egress_denied", "the personal source never grants egress")
        self._validate_source_key(source, key)
        if surface != "cli":
            raise SecretBrokerError("egress_denied", "secret egress requires the local CLI")
        if not isinstance(nonce, bytes) or len(nonce) != EGRESS_NONCE_BYTES:
            raise SecretBrokerError("input_invalid", "egress nonce is invalid")
        if not callable(writer):
            raise SecretBrokerError("input_invalid", "egress writer is invalid")

        def perform(correlation):
            policy = self.registry.policy(source)
            if policy.format != "dotenv":
                raise SecretBrokerError("egress_denied", "secret egress requires a dotenv source")
            if not self._owner_registration():
                # A project's config is agent-writable; only the Sandbox home's
                # own registration (the owner's) can grant a value leave the host.
                raise SecretBrokerError(
                    "egress_not_granted", "egress grants are read only from the Sandbox home's registration",
                    remedy="The host owner lists the source and its egressKeys in the config of "
                           "$SANDBOX_HOME itself, then retry without --source-project-dir.",
                )
            if key not in getattr(policy, "egress_keys", frozenset()):
                raise SecretBrokerError(
                    "egress_not_granted", "the source owner has not granted this key egress",
                    remedy="The host owner adds the exact key to the source's egressKeys, then retry.",
                )
            _, document = self._document(source)
            record = document.entries.get(key)
            if record is None:
                raise SecretBrokerError("key_missing", "secret key does not exist")
            value = self._entry_value(record)
            self._single_line(value)
            writer(value, egress_fingerprint(nonce, value))
            return success("egress", source=source, key=key, correlation_id=correlation)

        return self._operate("egress", source, (key,), surface, perform,
                             input_channel="ssh_stdout", destination="controller")

    def copy_from_remote(self, target_source: str, target_key: str, request, origin, *,
                         intent: str = "create", surface: str = "cli") -> dict:
        """Fetch one granted remote value straight into a local dotenv source.

        The value travels only inside ``origin.get``'s authenticated channel and
        this call. It is checked against the remote's nonce-keyed fingerprint
        before the write and read back afterwards; the result reports metadata
        and match booleans only.
        """
        from .remote_copy import EGRESS_NONCE_BYTES, RemoteGetRequest, egress_fingerprint
        if self._is_provider_source(target_source):
            raise SecretBrokerError(
                "update_denied", "provider sources do not accept secret-value updates",
            )
        self._validate_source_key(target_source, target_key)
        if surface != "cli":
            raise SecretBrokerError("update_denied", "secret copying requires the local CLI")
        if not isinstance(request, RemoteGetRequest):
            raise SecretBrokerError("input_invalid", "remote secret request is invalid")
        if not callable(getattr(origin, "get", None)):
            raise SecretBrokerError("input_invalid", "remote secret origin is invalid")
        if intent not in {"create", "replace", "either"}:
            raise SecretBrokerError("intent_conflict", "secret update intent is invalid")

        def perform(correlation):
            if self.registry.policy(target_source).format != "dotenv":
                raise SecretBrokerError(
                    "update_unsupported", "secret updates are not supported for this format",
                )
            # Fail on an unreadable or unparsable target before fetching anything.
            self._document(target_source)
            self._guard_new_local_key(target_source, target_key, intent)
            nonce = secure_random.token_bytes(EGRESS_NONCE_BYTES)
            answer = origin.get(request, nonce)
            value = answer.take()
            self._single_line(value)
            if not hmac.compare_digest(egress_fingerprint(nonce, value), answer.fingerprint):
                raise SecretBrokerError(
                    "transfer_mismatch", "the received value does not match the remote fingerprint",
                )
            remote_bucket = length_bucket(len(value))
            safe = self.registry.read(target_source)
            action, revision = update_source(
                safe, key=target_key, value=value,
                revision_key=load_revision_key(self.revision_key_path),
                intent=intent, skip_unchanged=True,
            )
            value = ""
            _, document = self._document(target_source)
            record = document.entries.get(target_key)
            stored = self._entry_value(record) if record is not None else ""
            matched = bool(stored) and hmac.compare_digest(
                egress_fingerprint(nonce, stored), answer.fingerprint)
            local_bucket = length_bucket(len(stored))
            stored = ""
            if not matched:
                raise SecretBrokerError(
                    "verification_failed", "the stored value does not match the remote fingerprint",
                )
            return success(
                "copy", source=target_source, key=target_key, remote=request.remote,
                remote_source=request.source, remote_key=request.key, action=action,
                revision=revision, reason_code=action, correlation_id=correlation,
                verification={
                    "remote": {"state": "present", "length_bucket": remote_bucket},
                    "local": {"state": "present", "length_bucket": local_bucket},
                    "length_match": remote_bucket == local_bucket,
                    "fingerprint_match": True,
                },
            )

        return self._operate("copy", target_source, (target_key,), surface, perform,
                             input_channel="remote_ssh", destination=request.origin)

    def generate(self, source: str, key: str, profile: str, **kwargs) -> dict:
        if self._is_provider_source(source):
            raise SecretBrokerError(
                "update_denied", "provider sources do not support secret generation",
            )
        return self.set(source, key, generated_value(profile), input_channel="generator", **kwargs)

    def reveal(self, source: str, key: str, consumer: Callable[[str], None], *,
               confirmed: bool, surface="cli") -> None:
        if self._is_provider_source(source):
            raise SecretBrokerError("reveal_denied", "provider secrets cannot be revealed")
        self._validate_source_key(source, key)
        if surface != "cli":
            raise SecretBrokerError("reveal_denied", "secret reveal is local human-only")
        def perform(correlation):
            if not confirmed:
                raise SecretBrokerError("confirmation_failed", "secret reveal confirmation did not match")
            _, document = self._document(source)
            record = document.entries.get(key)
            if record is None:
                raise SecretBrokerError("key_missing", "secret key does not exist")
            consumer(self._entry_value(record))
            return success("reveal", source=source, key=key, correlation_id=correlation)
        self._operate("reveal", source, (key,), surface, perform)
