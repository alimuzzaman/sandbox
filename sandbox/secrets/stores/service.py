"""Save and use secrets in a registered store (decision 0034).

``sb secrets --store NAME`` ends here. Every operation takes exact key names, is
audited before its first effect, and never returns a value. There is no list of the
names a store holds, no delete, no reveal, and no copy from a store into a file.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
import hmac
import time

from sandbox.secrets.models import MAX_OUTPUT_BYTES, MAX_SELECTED_KEYS, SecretBrokerError, success
from sandbox.secrets.ownership.models import canonical_json
from sandbox.secrets.ownership.protocol import wipe
from sandbox.secrets.policy import metadata, validate, validate_destination
from sandbox.secrets.runner import (
    refuse_escalation, run_with_secrets, validate_child_limits, validate_child_request,
)
from sandbox.secrets.service import SecretService, generated_value
from sandbox.secrets.writer import load_revision_key, opaque_revision

from .broker import StoreAdapter, check_store_value, store_error
from .config import load_stores
from .models import STORE_NAME_PATTERN, SecretStore, StoreGrant


MAX_WORK_SECONDS = 300
MAX_LOGIN_CHARS = 4_096
_INTENTS = ("create", "replace")
# What the server did instead of saving. Nothing is in the store after any of them,
# apart from ``unconfirmed``, where only a new look can tell.
_NOT_SAVED = {
    "exists": ("intent_conflict", "the store already has this key",
               "use --replace-only to change it, or --skip-unchanged if it may be the same value"),
    "missing": ("intent_conflict", "the store does not have this key",
                "use --create-only to add it"),
    "changed_since": ("revision_conflict", "the stored item changed since it was inspected",
                      "inspect the key again, then decide"),
    "refused": ("store_refused", "the store did not accept the value", None),
    "denied": ("provider_denied", "the store denied the request",
               "the saving login needs the Member role in this project"),
    "folder_missing": ("store_folder_missing", "the store does not have this folder",
                       "create the folder in Infisical, then run the command again"),
    "rate_limited": ("provider_rate_limited", "the store limited the number of requests",
                     "wait a minute, then run the command again"),
    "approval_pending": ("store_approval_pending",
                         "the store wants an approval first, so the value is not in use yet",
                         "approve the change in Infisical"),
    "unconfirmed": ("store_unconfirmed", "it is not known whether the store took the value",
                    "look with `sb secrets inspect --store` before you save it again"),
}

Confirm = Callable[[SecretStore, str, str, str], None]


def _names(keys: Iterable[object]) -> tuple[str, ...]:
    selected = tuple(keys)
    if not selected:
        raise SecretBrokerError("selection_invalid", "name the key; a store does not list its keys")
    if len(selected) > MAX_SELECTED_KEYS:
        raise SecretBrokerError("selection_too_large", "too many secret keys were selected")
    for key in selected:
        if not isinstance(key, str) or not STORE_NAME_PATTERN.match(key):
            raise SecretBrokerError(
                "key_invalid", "a store key is an uppercase name such as MY_API_KEY")
    if len(set(selected)) != len(selected):
        raise SecretBrokerError("selection_invalid", "secret keys must be unique")
    return selected


class StoreService:
    """Orders the checks, the audit record, the worker session and the public answer."""

    def __init__(self, secrets: SecretService, stores: Mapping[str, SecretStore], *, home: object,
                 adapter: StoreAdapter | None = None, credential_store=None,
                 confirm: Confirm | None = None) -> None:
        self._secrets = secrets
        self._stores = dict(stores)
        self._home = home
        self._adapter = adapter if adapter is not None else StoreAdapter()
        self._credentials = credential_store
        self._confirm = confirm

    # -- selection --------------------------------------------------------
    def store(self, name: object) -> SecretStore:
        found = self._stores.get(name) if isinstance(name, str) else None
        if found is None:
            known = ", ".join(sorted(self._stores)) or "none"
            raise SecretBrokerError("store_unknown", f"no such secret store; registered: {known}")
        return found

    @staticmethod
    def _folder(store: SecretStore, folder: object) -> str:
        """The folder to use; with a choice it must be named, never guessed."""
        if folder is None and len(store.folders) == 1:
            return store.folders[0]
        if folder not in store.folders:
            raise SecretBrokerError(
                "store_folder_required" if folder is None else "store_folder_unknown",
                f"choose one folder of this store: {', '.join(store.folders)}",
                remedy="add --folder /NAME")
        return folder

    def _operate(self, operation: str, store: SecretStore, folder: str | None, keys, callback, *,
                 profile=None, input_channel=None) -> dict:
        return self._secrets._operate(
            operation, f"store:{store.name}", tuple(keys), "cli", callback,
            profile=profile, input_channel=input_channel, destination=folder)

    # -- sessions ---------------------------------------------------------
    def _with_session(self, grant: StoreGrant, use: Callable):
        """Run one login's work; return its result and whether the login was closed."""
        steps = 4 + 4 * max(1, len(grant.names))
        seconds = min(MAX_WORK_SECONDS, grant.store.timeout_seconds * steps)
        session = self._adapter.open_session(grant, deadline=time.time() + seconds)
        with session:
            result = use(session)
        return result, session.revocation().status

    def _grant(self, store: SecretStore, capability: str, folder: str, names=()) -> StoreGrant:
        return store.grant(capability, folder, tuple(names), home=self._home)

    def _fetch(self, store: SecretStore, folder: str, names: tuple[str, ...]):
        (values, places, missing), closed = self._with_session(
            self._grant(store, "read", folder, names), lambda session: session.fetch(names))
        if missing is not None:
            raise SecretBrokerError(
                "key_missing", f"the store does not have the key {missing} in {folder}")
        return self._texts(values), places, closed

    @staticmethod
    def _texts(values: Mapping[str, bytearray]) -> dict[str, str]:
        try:
            return {name: bytes(buffer).decode("utf-8") for name, buffer in values.items()}
        finally:
            for buffer in values.values():
                wipe(buffer)

    def _revision(self, store: SecretStore, folder: str, name: str, place: list | None) -> str | None:
        if place is None:
            return None
        return opaque_revision(load_revision_key(self._secrets.revision_key_path), canonical_json(
            ["store", store.endpoint, store.project_id, store.environment, folder, name, *place]))

    # -- registration and login ------------------------------------------
    def registered(self) -> dict:
        """What this machine's owner registered. It reads no login and asks no server."""
        return success("store_list", stores=[
            {"store": store.name, "domain": store.domain, "endpoint": store.endpoint,
             "environment": store.environment, "folders": list(store.folders),
             "operations": list(store.operations), "confirm_writes": store.confirm_writes}
            for _name, store in sorted(self._stores.items())])

    @staticmethod
    def capabilities(store: SecretStore) -> tuple[str, ...]:
        return ("read", "write") if store.operations else ("read",)

    def check(self, name: str) -> dict:
        """Sign in with every login of this store and read nothing."""
        store = self.store(name)

        def perform(correlation):
            logins = {capability: self._login_state(store, capability)
                      for capability in self.capabilities(store)}
            return self._login_answer("store_check", store, logins, correlation)
        return self._operate("store_check", store, None, (), perform)

    @staticmethod
    def _login_answer(operation: str, store: SecretStore, found: Mapping[str, tuple[str, bool]],
                      correlation: str) -> dict:
        logins = {capability: state for capability, (state, _closed) in found.items()}
        problem = next((state for state in logins.values() if state != "ready"), None)
        return {**success(operation, store=store.name, logins=logins, reason_code=problem,
                          login_closed=all(closed for _state, closed in found.values()),
                          correlation_id=correlation), "ok": problem is None}

    def _login_state(self, store: SecretStore, capability: str) -> tuple[str, bool]:
        """What one login answers, and whether its access is over again."""
        try:
            _nothing, closed = self._with_session(
                self._grant(store, capability, store.folders[0]), lambda _session: None)
        except SecretBrokerError as exc:
            return exc.code, True    # The error itself is the news.
        return "ready", closed == "revoked"

    def login(self, name: str, read_logins: Callable[[SecretStore, tuple[str, ...]], Mapping[str, str]],
              *, approve: Callable[[SecretStore], None]) -> dict:
        """Keep this device's logins in its own key store, after the owner's approval.

        An older login of the same registration is replaced, so a login that stopped
        half-way is repaired by running it again.
        """
        store = self.store(name)
        if self._credentials is None:
            raise store_error("credential_backend_unavailable")
        wanted = self.capabilities(store)
        grants = {capability: self._grant(store, capability, store.folders[0])
                  for capability in wanted}

        def perform(correlation):
            approve(store)
            logins = dict(read_logins(store, wanted))
            try:
                if set(logins) != set(wanted) or len(set(logins.values())) != len(wanted):
                    raise SecretBrokerError(
                        "input_invalid", "give one different client secret for each login")
                # Checked before the first one is kept: it replaces a login that may work.
                if any(not isinstance(login, str) or not 1 <= len(login) <= MAX_LOGIN_CHARS
                       or not login.isascii() or not login.isprintable() or " " in login
                       for login in logins.values()):
                    raise SecretBrokerError(
                        "input_invalid", "a client secret is one word without control characters")
                for capability in wanted:
                    self._keep(grants[capability], logins[capability])
            finally:
                logins.clear()
            states = {capability: self._login_state(store, capability) for capability in wanted}
            return self._login_answer("store_login", store, states, correlation)
        return self._operate("store_login", store, None, (), perform)

    def _keep(self, grant: StoreGrant, login: str) -> None:
        try:
            self._credentials.put(grant, login, intent="create")
        except SecretBrokerError as exc:
            if exc.code != "credential_exists":
                raise
            self._credentials.put(grant, login, intent="replace")

    # -- save -------------------------------------------------------------
    def writable(self, name: str, folder: str | None, key: str, intent: str
                 ) -> tuple[SecretStore, str, str]:
        """The store, folder and key of one save, or the reason why it cannot happen."""
        store = self.store(name)
        place = self._folder(store, folder)
        key, = _names((key,))
        if intent not in _INTENTS:
            raise SecretBrokerError("intent_conflict", "secret update intent is invalid")
        if not store.operations:
            store.client_for("write")
        if intent not in store.operations:
            raise SecretBrokerError(
                "store_operation_denied", f"this store is not registered to {intent} keys")
        return store, place, key

    def set(self, name: str, folder: str | None, key: str, value: str | None = None, *,
            intent: str = "create", expected_revision: str | None = None,
            validation_profile: str | None = None, skip_unchanged: bool = False,
            input_channel: str = "tty", reference: tuple[str, str] | None = None,
            generator: str | None = None) -> dict:
        """Save one value: given, copied from a file source, or generated here."""
        store, place, key = self.writable(name, folder, key, intent)
        if sum(item is not None for item in (value, reference, generator)) != 1:
            raise SecretBrokerError("input_invalid", "give exactly one source for the value")
        if value is not None and (not isinstance(value, str) or not value):
            raise SecretBrokerError("input_invalid", "secret input must be non-empty text")
        if reference is not None:
            if self._secrets._is_provider_source(reference[0]):
                raise SecretBrokerError("update_denied", "a reference must be a file source")
            self._secrets._validate_source_key(*reference)
            input_channel = "reference"
        if generator is not None:
            value, input_channel = generated_value(generator), "generator"
        grant = self._grant(store, "write", place, (key,))

        def perform(correlation):
            text = value if reference is None else self._referenced(*reference)
            checked = None
            if validation_profile:
                checked = validate(validation_profile, key, text)
                if checked["syntax"] != "pass":
                    raise SecretBrokerError("shape_failed", "secret input failed the requested profile")
            buffer = bytearray(text.encode("utf-8", errors="strict"))
            text = None
            try:
                check_store_value(key, buffer)
                if store.confirm_writes:
                    if self._confirm is None:
                        raise SecretBrokerError(
                            "confirmation_required", "this store asks its owner before every save")
                    self._confirm(store, place, key, intent)
                (action, at), closed = self._with_session(grant, lambda session: self._save(
                    session, store, place, key, buffer, intent=intent,
                    expected_revision=expected_revision, skip_unchanged=skip_unchanged))
            finally:
                wipe(buffer)
            if action in _NOT_SAVED:
                code, message, remedy = _NOT_SAVED[action]
                raise SecretBrokerError(code, message, remedy=remedy)
            return success(
                "set", store=store.name, folder=place, key=key, action=action,
                revision=self._revision(store, place, key, at), validation=checked,
                login_closed=closed == "revoked", reason_code=action, correlation_id=correlation)
        return self._operate("set", store, place, (key,), perform,
                             profile=validation_profile, input_channel=input_channel)

    def _referenced(self, source: str, key: str) -> str:
        _safe, document = self._secrets._document(source)
        record = document.entries.get(key)
        if record is None:
            raise SecretBrokerError("key_missing", "referenced secret key does not exist")
        return self._secrets._entry_value(record)

    def _save(self, session, store, folder, key, buffer, *, intent, expected_revision, skip_unchanged):
        expected = None
        if expected_revision is not None:
            expected = session.probe(key)
            current = self._revision(store, folder, key, expected)
            if (current is None or not isinstance(expected_revision, str)
                    or not hmac.compare_digest(current.encode(), expected_revision.encode())):
                return "changed_since", None
        return session.save(key, buffer, intent=intent, skip_unchanged=skip_unchanged,
                            expected=expected)

    # -- look and use -----------------------------------------------------
    def inspect(self, name: str, folder: str | None, keys: Sequence[str], *, mode: str = "keys",
                exact_length: bool = False) -> dict:
        """``keys`` asks only whether a name exists; ``metadata`` also reads its shape."""
        store = self.store(name)
        place = self._folder(store, folder)
        names = _names(keys)
        if mode not in {"keys", "metadata"}:
            raise SecretBrokerError("mode_invalid", "a store supports only --mode keys and metadata")
        if exact_length:
            raise SecretBrokerError("exact_length_denied", "a store does not give the exact length")

        def look(session):
            places = {key: session.probe(key) for key in names}
            texts = {}
            while mode == "metadata" and not texts:
                present = tuple(key for key in names if places[key] is not None)
                if not present:
                    break
                values, found, missing = session.fetch(present)
                if missing is not None:
                    places[missing] = None    # Deleted since the probe; read the others.
                    continue
                texts = self._texts(values)
                places.update(found)
            try:
                return places, {key: metadata(key, text) for key, text in texts.items()}
            finally:
                texts.clear()

        def perform(correlation):
            (places, shapes), closed = self._with_session(
                self._grant(store, "read", place, names), look)
            present = tuple(key for key in names if places[key] is not None)
            entries = [{"key": key, "state": "missing"} if places[key] is None else
                       {"key": key, "state": "present", **shapes.get(key, {}),
                        "revision": self._revision(store, place, key, places[key])}
                       for key in names]
            return success(mode, store=store.name, folder=place, entries=entries, count=len(present),
                           login_closed=closed == "revoked", correlation_id=correlation)
        return self._operate(mode, store, place, names, perform)

    def validate(self, name: str, folder: str | None, key: str, profile: str) -> dict:
        store = self.store(name)
        place = self._folder(store, folder)
        names = _names((key,))

        def perform(correlation):
            texts, _places, closed = self._fetch(store, place, names)
            return success("validate", store=store.name, folder=place,
                           validation=validate(profile, key, texts.pop(key)),
                           login_closed=closed == "revoked", correlation_id=correlation)
        return self._operate("validate", store, place, names, perform, profile=profile)

    def run(self, name: str, folder: str | None, bindings: Sequence[tuple[str, str]],
            argv: Sequence[str], *, timeout_seconds: int = 300,
            max_output_bytes: int = MAX_OUTPUT_BYTES) -> dict:
        """Give the named values to one direct child, exactly as with a file source."""
        store = self.store(name)
        place = self._folder(store, folder)
        names = _names(key for key, _destination in bindings)
        destinations = [destination for _key, destination in bindings]
        for destination in destinations:
            if not isinstance(destination, str):
                raise SecretBrokerError("destination_denied", "secret destination is invalid")
            validate_destination(destination)
        if len(set(destinations)) != len(destinations):
            raise SecretBrokerError("destination_denied", "secret destinations must be unique")
        # A command that cannot start must not cost a login and a read.
        validate_child_request(argv, {destination: "x" for destination in destinations})
        refuse_escalation(argv)
        validate_child_limits(timeout_seconds, max_output_bytes)

        def perform(correlation):
            texts, _places, closed = self._fetch(store, place, names)
            values = {destination: texts.pop(key) for key, destination in bindings}
            try:
                result = run_with_secrets(argv, secrets=values, timeout_seconds=timeout_seconds,
                                          max_output_bytes=max_output_bytes)
            finally:
                values.clear()
            return success("run", store=store.name, folder=place, result=result.as_dict(),
                           keys=list(names), login_closed=closed == "revoked",
                           correlation_id=correlation)
        return self._operate("use", store, place, names, perform)


def build_store_service(secrets: SecretService, *, home: object, confirm: Confirm | None = None,
                        sign_in: bool = True) -> StoreService:
    """Compose the service of this machine.

    Call it before a secret is read from stdin: opening the key store can start this
    command again in the Python that has the key store library.
    """
    stores = load_stores(home)
    credentials = None
    if sign_in and stores:
        from sandbox.secrets.credentials.manifest import create_credential_store
        try:
            credentials = create_credential_store()
        except RuntimeError:
            raise store_error("credential_backend_unavailable") from None
        credentials.prepare()
    return StoreService(secrets, stores, home=home, credential_store=credentials, confirm=confirm)


def new_local_key_guard(home: object) -> Callable[[], None]:
    """Refuse a new key in the personal file while a store of this machine takes new keys.

    A registration that cannot be read refuses too: without it nobody can say where the
    key belongs. Reading, using and replacing keys that are already there is unaffected.
    """
    def guard() -> None:
        takes = sorted(name for name, store in load_stores(home).items()
                       if "create" in store.operations)
        if takes:
            raise SecretBrokerError(
                "store_preferred", "new secrets go to a secret store, not to the personal file",
                remedy=f"use --store {' or --store '.join(takes)} instead of the file source; "
                       "--local-only keeps a key on this machine on purpose")
    return guard
