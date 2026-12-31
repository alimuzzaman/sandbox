"""Parent side of the store worker: one process and one login per session."""

from __future__ import annotations

from collections.abc import Sequence
import math
from pathlib import Path
import sys
import time
import unicodedata

from sandbox.secrets.models import SecretBrokerError
from sandbox.secrets.ownership.broker import (
    BrokerOwnershipAdapter, BrokerOwnershipSession, check_create_value,
)
from sandbox.secrets.ownership.protocol import PROTOCOL_VERSION, ProtocolError, WorkerError, wipe

from .models import StoreGrant, validate_store_grant


# What the worker reports about one save, and whether the value is in the store now.
SAVED_ACTIONS = frozenset(("created", "updated", "already_current"))
REFUSED_ACTIONS = frozenset((
    "exists", "missing", "changed_since", "refused", "denied", "folder_missing", "rate_limited",
    "approval_pending", "unconfirmed",
))
_UNREACHABLE = ("Nothing was read or saved. Check that this machine is on the tailnet and that "
                "the server is up, then run the same command again. Sandbox does not use an "
                "older copy.")
_REMEDIES = {
    "endpoint_unreachable": _UNREACHABLE,
    "operation_timeout": _UNREACHABLE,
    "credential_missing": "The machine's owner runs `sb secrets store login NAME` once. A change "
                          "of the registration needs a new login.",
    "credential_locked": "Unlock the desktop key store of this machine, then try again.",
    "authentication_denied": "The login was removed or replaced in Infisical. The owner makes a new one.",
}
_MESSAGES = {
    "authority_mismatch": "secret store grant does not match its registration",
    "credential_backend_unavailable": "this machine's key store is unavailable",
    "credential_locked": "this machine's key store is locked",
    "credential_missing": "this machine has no login for the secret store",
    "credential_store_failed": "this machine's key store failed",
    "credential_scope_invalid": "the stored login has an invalid shape",
    "authentication_denied": "the secret store refused the login",
    "endpoint_unreachable": "the secret store server cannot be reached",
    "endpoint_untrusted": "the secret store server has no trusted HTTPS certificate",
    "operation_timeout": "the secret store server did not answer in time",
    "provider_denied": "the secret store denied the request",
    "provider_rate_limited": "the secret store limited the number of requests",
    "provider_failed": "the secret store request failed",
    "response_invalid": "the secret store gave an answer Sandbox does not accept",
    "response_too_large": "the secret store answer is too large",
    "item_unavailable": "the secret store does not have this item",
}


def store_error(code: str) -> SecretBrokerError:
    if code not in _MESSAGES:
        code = "provider_failed"
    return SecretBrokerError(code, _MESSAGES[code], remedy=_REMEDIES.get(code),
                             retryable=code in ("endpoint_unreachable", "operation_timeout",
                                                "provider_rate_limited"))


def deliverable(text: str) -> bool:
    """Whether output filtering can hide this value; it drops control and format characters."""
    return not any(unicodedata.category(char) in {"Cc", "Cf"} and char not in "\t\n\r"
                   for char in text)


def check_store_value(name: str, value: bytes | bytearray) -> None:
    """Refuse a value that Infisical would change or that no command could use later."""
    check_create_value(name, value)
    if not value or not deliverable(bytes(value).decode("utf-8")):
        raise SecretBrokerError(
            "value_unsupported", "the value is empty or holds control characters")


def _place(value: object) -> bool:
    return (type(value) is list and len(value) == 2 and isinstance(value[0], str) and value[0].isascii()
            and type(value[1]) is int and value[1] >= 1)


class StoreSession(BrokerOwnershipSession):
    """One worker process, one login; use as a context manager."""

    _grant: StoreGrant

    def _check_grant(self) -> None:
        validate_store_grant(self._grant)

    def _open_frame(self) -> dict:
        grant = self._grant
        return {
            "version": PROTOCOL_VERSION, "op": "open", "deadline": self._deadline_wall,
            "grant": {
                "store": grant.store.name, "registration": grant.store.as_registered(),
                "capability": grant.capability, "folder": grant.destination.path,
                "names": list(grant.names), "home": grant.home,
                "authorityDigest": grant.authority_digest,
            },
        }

    def _fail(self, exc: BaseException) -> SecretBrokerError:
        return store_error(super()._fail(exc).code)

    def __enter__(self) -> "StoreSession":
        try:
            super().__enter__()
        except SecretBrokerError as exc:
            raise store_error(exc.code) from None
        return self

    def _answer(self, exc: BaseException) -> SecretBrokerError:
        error = self._fail(exc)
        if isinstance(exc, WorkerError):
            self._broken = False    # A fixed refusal of one item; the worker still answers.
        return error

    def probe(self, name: str) -> list | None:
        """Identity and version of one item, or None when the folder does not hold it."""
        self._names([name])
        channel = self._require_channel()
        try:
            channel.send_json({"op": "probe", "name": name})
            reply = channel.recv_json("probe")
            if (set(reply) != {"op", "name", "at"} or reply["name"] != name
                    or not (reply["at"] is None or _place(reply["at"]))):
                raise ProtocolError()
        except (ProtocolError, WorkerError) as exc:
            raise self._answer(exc) from None
        return reply["at"]

    def save(self, name: str, value: bytearray, *, intent: str, skip_unchanged: bool,
             expected: list | None) -> tuple[str, list | None]:
        """Create or update one item, and compare the stored value before reporting it."""
        self._names([name])
        if self._grant.capability != "write" or name in self._started:
            raise store_error("authority_mismatch")
        check_store_value(name, value)
        channel = self._require_channel()
        self._started.add(name)
        try:
            channel.send_json({"op": "save", "name": name, "intent": intent,
                               "skipUnchanged": skip_unchanged, "expected": expected})
            channel.send_value(value)
        except (ProtocolError, WorkerError) as exc:
            raise self._answer(exc) from None
        try:
            reply = channel.recv_json("saved")
            action, place = reply.get("action"), reply.get("at")
            if (set(reply) != {"op", "name", "action", "at"} or reply["name"] != name
                    or action not in SAVED_ACTIONS | REFUSED_ACTIONS
                    or _place(place) != (action in SAVED_ACTIONS)):
                raise ProtocolError()
        except WorkerError as exc:
            raise self._answer(exc) from None
        except ProtocolError:
            # The request may have been sent; only a new look at the store can tell.
            self._broken = True
            return "unconfirmed", None
        return action, place

    def fetch(self, names: Sequence[str]) -> tuple[dict[str, bytearray], dict[str, list], str | None]:
        """Values and places of the named items, or the first name that does not exist."""
        if self._grant.capability != "read":
            raise store_error("authority_mismatch")
        selected = self._names(names)
        channel = self._require_channel()
        values: dict[str, bytearray] = {}
        places: dict[str, list] = {}
        missing = None
        try:
            channel.send_json({"op": "read", "names": selected})
            while missing is None:
                message = channel.recv_json()
                if message == {"op": "done"}:
                    break
                name = message.get("name")
                if name not in selected or name in values:
                    raise ProtocolError()
                if message == {"op": "missing", "name": name}:
                    missing = name
                elif set(message) == {"op", "name", "at"} and message["op"] == "value" \
                        and _place(message["at"]):
                    places[name] = message["at"]
                    values[name] = channel.recv_value()
                else:
                    raise ProtocolError()
            if missing is None and set(values) != set(selected):
                raise ProtocolError()
        except (ProtocolError, WorkerError) as exc:
            for buffer in values.values():
                wipe(buffer)
            raise self._answer(exc) from None
        if missing is not None:
            for buffer in values.values():
                wipe(buffer)
            return {}, {}, missing
        return values, places, None


class StoreAdapter(BrokerOwnershipAdapter):
    """Starts the private store worker with the reviewed environment and command form."""

    @staticmethod
    def _command() -> list[str]:
        root = str(Path(__file__).resolve().parents[3])
        code = ("import sys;sys.path.insert(0," + repr(root) + ");"
                "from sandbox.secrets.stores.worker import main;main()")
        return [sys.executable, "-I", "-c", code]

    def open_session(self, grant: StoreGrant, *, deadline: float) -> StoreSession:
        validate_store_grant(grant)
        if (isinstance(deadline, bool) or not isinstance(deadline, (int, float))
                or not math.isfinite(deadline) or deadline <= time.time()):
            raise store_error("operation_timeout")
        return StoreSession(self, grant, float(deadline))


__all__ = ["REFUSED_ACTIONS", "SAVED_ACTIONS", "StoreAdapter", "StoreSession", "check_store_value",
           "deliverable", "store_error"]
