"""Read ``$SANDBOX_HOME/secret-stores.json``, the machine owner's list of stores.

The file is separate from ``sandbox.config.json`` on purpose. An older Sandbox refuses
a config with a key it does not know, and a machine can run several revisions at once.
Messages never repeat what the file holds.
"""

from __future__ import annotations

from collections.abc import Mapping
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat

from sandbox.secrets.models import SecretBrokerError
from sandbox.secrets.provider_identity import canonical_https_origin

from .models import OPERATIONS, SecretStore


STORES_FILE = "secret-stores.json"
MAX_FILE_BYTES = 65_536
MAX_STORES = 16
MAX_FOLDERS = 32
_NAME = re.compile(r"\A[a-z0-9](?:[a-z0-9-]{0,30}[a-z0-9])?\Z")
_IDENTIFIER = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._:-]{0,255}\Z")
_ENVIRONMENT = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z")
_FOLDER = re.compile(r"\A/(?:[A-Za-z0-9_-]{1,64}(?:/[A-Za-z0-9_-]{1,64}){0,7})?\Z")
_DOMAINS = ("office", "personal")
_REQUIRED = frozenset(("domain", "endpoint", "projectId", "environment", "folders", "readClientId"))
_OPTIONAL = frozenset(("writeClientId", "operations", "confirmWrites", "timeoutSeconds"))


def _invalid(detail: str) -> SecretBrokerError:
    return SecretBrokerError("store_config_invalid", f"secret store registration: {detail}")


def _pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _constant(_value: str) -> None:
    raise ValueError("constant")


def _read(path: Path) -> bytes | None:
    """Bytes of the owner's own file, or None when there is none."""
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0) \
        | getattr(os, "O_NONBLOCK", 0)
    try:
        descriptor = os.open(path, flags)
    except FileNotFoundError:
        return None
    except OSError:
        raise _invalid("the file cannot be opened safely") from None
    try:
        info = os.fstat(descriptor)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) & 0o077):
            raise _invalid("the file must be a regular file that only you can read and write (mode 600)")
        content = b""
        while len(content) <= MAX_FILE_BYTES:
            chunk = os.read(descriptor, MAX_FILE_BYTES + 1 - len(content))
            if not chunk:
                return content
            content += chunk
        raise _invalid("the file is too large")
    finally:
        os.close(descriptor)


def _text(value: object, pattern: re.Pattern[str], detail: str) -> str:
    if not isinstance(value, str) or not pattern.match(value):
        raise _invalid(detail)
    return value


def _folders(value: object) -> tuple[str, ...]:
    if (not isinstance(value, list) or not 1 <= len(value) <= MAX_FOLDERS
            or any(not isinstance(item, str) or not _FOLDER.match(item)
                   or str(PurePosixPath(item)) != item for item in value)
            or len(set(value)) != len(value)):
        raise _invalid(f"folders must be 1 to {MAX_FOLDERS} different absolute folder paths")
    return tuple(sorted(value))


def _store(name: str, value: object) -> SecretStore:
    if (not isinstance(value, Mapping) or not _REQUIRED <= set(value)
            or set(value) - _REQUIRED - _OPTIONAL):
        raise _invalid("a store has missing or unknown fields")
    if value["domain"] not in _DOMAINS:
        raise _invalid("domain must be office or personal")
    try:
        endpoint = canonical_https_origin(value["endpoint"])
    except ValueError:
        raise _invalid("endpoint must be a canonical HTTPS origin") from None
    reader = _text(value["readClientId"], _IDENTIFIER, "readClientId is invalid")
    writer = value.get("writeClientId")
    if writer is not None:
        _text(writer, _IDENTIFIER, "writeClientId is invalid")
        if writer == reader:
            raise _invalid("reading and writing need two different logins")
    operations = value.get("operations", ["create"] if writer is not None else [])
    if (not isinstance(operations, list) or any(item not in OPERATIONS for item in operations)
            or len(set(operations)) != len(operations)):
        raise _invalid("operations may hold create and replace")
    if bool(operations) != (writer is not None):
        raise _invalid("operations and writeClientId belong together")
    confirm = value.get("confirmWrites", True)
    if not isinstance(confirm, bool):
        raise _invalid("confirmWrites must be true or false")
    seconds = value.get("timeoutSeconds", 20)
    if isinstance(seconds, bool) or not isinstance(seconds, int) or not 1 <= seconds <= 60:
        raise _invalid("timeoutSeconds must be 1 to 60")
    return SecretStore(
        name=name, domain=value["domain"], endpoint=endpoint,
        project_id=_text(value["projectId"], _IDENTIFIER, "projectId is invalid"),
        environment=_text(value["environment"], _ENVIRONMENT, "environment is invalid"),
        folders=_folders(value["folders"]), read_client_id=reader, write_client_id=writer,
        operations=tuple(item for item in OPERATIONS if item in operations),
        confirm_writes=confirm, timeout_seconds=seconds,
    )


def store_from_registered(name: object, value: object) -> SecretStore:
    """Rebuild one store from ``as_registered()``; the result must be the same document."""
    if not isinstance(name, str) or not _NAME.match(name):
        raise _invalid("a store name must be a short lowercase name")
    store = _store(name, value)
    if store.as_registered() != value:
        raise _invalid("the registration is not in its normal form")
    return store


def parse_stores(content: bytes) -> dict[str, SecretStore]:
    try:
        document = json.loads(content.decode("utf-8"), object_pairs_hook=_pairs,
                              parse_constant=_constant)
    except (UnicodeDecodeError, ValueError, RecursionError):
        document = None
    if (not isinstance(document, dict) or set(document) != {"version", "stores"}
            or document["version"] != 1 or isinstance(document["version"], bool)
            or not isinstance(document["stores"], dict) or len(document["stores"]) > MAX_STORES):
        raise _invalid('the file must be {"version": 1, "stores": {...}}')
    stores: dict[str, SecretStore] = {}
    domains: dict[tuple[str, str], str] = {}
    logins: dict[tuple[str, str], tuple[str, str]] = {}
    for name, value in document["stores"].items():
        if not _NAME.match(name):
            raise _invalid("a store name must be a short lowercase name")
        store = _store(name, value)
        # Infisical gives a login the whole project, so one project has one domain,
        # and a login has one role.
        if domains.setdefault((store.endpoint, store.project_id), store.domain) != store.domain:
            raise _invalid("office and personal stores must be in different Infisical projects")
        for role, client in (("read", store.read_client_id), ("write", store.write_client_id)):
            if client is None:
                continue
            place = (store.project_id, role)
            if logins.setdefault((store.endpoint, client), place) != place:
                raise _invalid("a login belongs to one project and either reads or writes")
        stores[name] = store
    return stores


def load_stores(home: object) -> dict[str, SecretStore]:
    """Every store this machine's owner registered; none when there is no file."""
    content = _read(Path(home) / STORES_FILE)
    return {} if content is None else parse_stores(content)
