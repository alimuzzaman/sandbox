"""Private store worker: one grant, one login, exact names in one folder.

It reuses the ownership worker's transport, login, frame protocol and token revoke.
The only calls it adds are an exact create and an exact update of one named item.
There is no list, search, delete, export or administration call. A value leaves this
process in one way: a ``V`` frame that answers ``read`` under a read grant.
"""

from __future__ import annotations

import hmac
import json
import urllib.parse

from sandbox.secrets.credentials.base import locator_for_store
from sandbox.secrets.models import CredentialLocator, SecretBrokerError
from sandbox.secrets.ownership.models import Destination
from sandbox.secrets.ownership.protocol import ProtocolError, wipe
from sandbox.secrets.ownership.worker import (
    HIDDEN_VALUE_MASK, SECRET_PREFIX, _NotSent, _Uncertain, _Worker, main as _main,
)
from sandbox.secrets.providers.base import MAX_PROVIDER_VALUE_BYTES
from sandbox.secrets.providers.infisical import _decode_json

from .broker import check_store_value, deliverable
from .config import store_from_registered
from .models import StoreGrant, authority_mismatch


GRANT_KEYS = frozenset(("store", "registration", "capability", "folder", "names", "home",
                        "authorityDigest"))
_STATUS_CODES = {401: "provider_denied", 403: "provider_denied", 404: "item_unavailable",
                 429: "provider_rate_limited"}
_REFUSED = {400: "refused", 401: "denied", 403: "denied", 404: "folder_missing",
            422: "refused", 429: "rate_limited"}
_COMMENT = "Saved by sb secrets"


class _Failed(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class StoreWorker(_Worker):
    user_agent = "sandbox-secret-store/1"
    grant_keys = GRANT_KEYS

    # -- authority --------------------------------------------------------
    @staticmethod
    def _grant_from_frame(frame: dict) -> StoreGrant:
        store = store_from_registered(frame["store"], frame["registration"])
        names = frame["names"]
        if type(names) is not list or not isinstance(frame["folder"], str):
            raise authority_mismatch()
        return StoreGrant(
            store=store, capability=frame["capability"], names=tuple(names), home=frame["home"],
            authority_digest=frame["authorityDigest"],
            destination=Destination(
                endpoint=store.endpoint, project_id=store.project_id,
                environment=store.environment, path=frame["folder"],
                read_client_id=store.read_client_id, create_client_id=store.write_client_id,
                timeout_seconds=store.timeout_seconds),
        )

    def _validated_locator(self) -> CredentialLocator:
        return locator_for_store(self.grant)

    # -- operations -------------------------------------------------------
    def serve(self) -> int:
        while True:
            message = self.channel.recv_json()
            op = message.get("op")
            if op == "close" and set(message) == {"op"}:
                self.channel.send_json({"op": "closed", "revocation": self.revoke()})
                return 0
            if op == "probe" and set(message) == {"op", "name"}:
                self._probe(self._name(message["name"]))
            elif op == "read" and set(message) == {"op", "names"}:
                self._read(self._names(message["names"]))
            elif op == "save" and set(message) == {"op", "name", "intent", "skipUnchanged", "expected"}:
                self._save(message)
            else:
                raise ProtocolError()

    def _lookup(self, name: str, *, view: bool) -> dict | None:
        """The exact item, or None when the folder does not hold it."""
        body = None
        try:
            try:
                status, body = self._request("GET", self._secret_target(name, view=view))
            except (_NotSent, _Uncertain) as exc:
                raise _Failed(exc.code) from None
            if status == 404 and self._is_object(body):
                return None
            if status != 200:
                raise _Failed(_STATUS_CODES.get(status, "provider_failed"))
            record = self._record(body, name)
            if record is None or not self._place(record):
                raise _Failed("response_invalid")
            value = record.get("secretValue")
            if view:
                if record.get("secretValueHidden", False) is not False or not isinstance(value, str):
                    raise _Failed("response_invalid")
            elif value not in (None, "", HIDDEN_VALUE_MASK):
                raise _Failed("response_invalid")
            return record
        finally:
            wipe(body)

    @staticmethod
    def _is_object(body: bytearray) -> bool:
        try:
            return type(_decode_json(body)) is dict
        except SecretBrokerError:
            return False

    @staticmethod
    def _place(record: dict) -> list | None:
        """Identity and version of an item; together they change with every update."""
        identity, version = record.get("id"), record.get("version")
        if (not isinstance(identity, str) or not 1 <= len(identity) <= 128 or not identity.isascii()
                or isinstance(version, bool) or not isinstance(version, int) or version < 1):
            return None
        return [identity, version]

    @staticmethod
    def _equal(record: dict, value: bytearray) -> bool:
        stored = None
        try:
            stored = bytearray(record["secretValue"].encode("utf-8", errors="strict"))
            return hmac.compare_digest(stored, value)
        except UnicodeError:
            return False
        finally:
            wipe(stored)

    def _probe(self, name: str) -> None:
        try:
            record = self._lookup(name, view=False)
        except _Failed as exc:
            self.channel.send_error(exc.code)
            return
        self.channel.send_json({"op": "probe", "name": name,
                                "at": None if record is None else self._place(record)})

    def _read(self, names: list[str]) -> None:
        if self.grant.capability != "read":
            raise ProtocolError()
        for name in names:
            buffer = None
            try:
                record = self._lookup(name, view=True)
                if record is None:
                    self.channel.send_json({"op": "missing", "name": name})
                    return
                buffer = self._deliverable(record["secretValue"])
                place = self._place(record)
                record = None
            except _Failed as exc:
                self.channel.send_error(exc.code)
                return
            try:
                self.channel.send_json({"op": "value", "name": name, "at": place})
                self.channel.send_value(buffer)
            finally:
                wipe(buffer)
        self.channel.send_json({"op": "done"})

    @staticmethod
    def _deliverable(text: str) -> bytearray:
        if not deliverable(text):
            raise _Failed("response_invalid")
        try:
            encoded = bytearray(text.encode("utf-8", errors="strict"))
        except UnicodeEncodeError:
            raise _Failed("response_invalid") from None
        if len(encoded) > MAX_PROVIDER_VALUE_BYTES:
            wipe(encoded)
            raise _Failed("response_too_large")
        return encoded

    def _save(self, message: dict) -> None:
        name = self._name(message["name"])
        intent, skip, expected = message["intent"], message["skipUnchanged"], message["expected"]
        value = self.channel.recv_value()
        try:
            if (self.grant.capability != "write" or intent not in self.grant.store.operations
                    or type(skip) is not bool or name in self.started
                    or not (expected is None or type(expected) is list and len(expected) == 2)):
                raise ProtocolError()
            try:
                check_store_value(name, value)
            except SecretBrokerError:
                raise ProtocolError() from None
            self.started.add(name)       # Never a second write of one name in one session.
            try:
                action, place = self._saved(name, value, intent, skip, expected)
            except _Failed as exc:
                self.channel.send_error(exc.code)
                return
            self.channel.send_json({"op": "saved", "name": name, "action": action, "at": place})
        finally:
            wipe(value)

    def _saved(self, name: str, value: bytearray, intent: str, skip: bool,
               expected: list | None) -> tuple[str, list | None]:
        current = self._lookup(name, view=skip)
        place = None if current is None else self._place(current)
        if expected is not None and expected != place:
            return "changed_since", None
        if current is not None and skip and self._equal(current, value):
            return "already_current", place
        current = None
        if (intent == "create") != (place is None):
            return ("exists" if intent == "create" else "missing"), None
        outcome = self._send(name, value, intent)
        if outcome not in ("accepted", "unknown"):
            return outcome, None
        # Accepted or not known: only the stored item says what is true now.
        try:
            stored = self._lookup(name, view=True)
        except _Failed:
            return "unconfirmed", None
        if stored is not None and self._equal(stored, value):
            return ("created" if intent == "create" else "updated"), self._place(stored)
        # A request without an answer can still arrive, so an old value proves nothing.
        return "unconfirmed", None

    def _send(self, name: str, value: bytearray, intent: str) -> str:
        """One create or update request; never repeated."""
        place = self.grant.destination
        body = response = None
        fields = {"projectId": place.project_id, "environment": place.environment,
                  "secretPath": place.path, "type": "shared"}
        try:
            fields["secretValue"] = bytes(value).decode("utf-8", errors="strict")
            if intent == "create":
                fields["secretComment"] = _COMMENT
            body = bytearray(json.dumps(fields, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
            fields.clear()
            try:
                status, response = self._request(
                    "POST" if intent == "create" else "PATCH",
                    SECRET_PREFIX + urllib.parse.quote(name, safe=""), body)
            except _NotSent as exc:
                raise _Failed(exc.code) from None
            except _Uncertain:
                return "unknown"
            try:
                data = _decode_json(response)
            except SecretBrokerError:
                data = None
            if 200 <= status < 300:
                if type(data) is dict and set(data) == {"approval"}:
                    return "approval_pending"
                return "accepted" if type(data) is dict and set(data) == {"secret"} else "unknown"
            if (status == 400 and intent == "create" and type(data) is dict
                    and isinstance(data.get("message"), str)
                    and data["message"].startswith(f"Secret '{name}' already exists")):
                return "exists"
            if status == 404 and intent == "replace":
                return "missing"    # It was there a moment ago: the item or its folder is gone.
            return _REFUSED.get(status, "unknown")
        finally:
            fields.clear()
            data = None
            wipe(body)
            wipe(response)


def main() -> None:
    _main(StoreWorker)


if __name__ == "__main__":
    main()
