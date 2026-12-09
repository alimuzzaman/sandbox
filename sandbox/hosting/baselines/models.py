"""Strict immutable value types for hosted site baseline contracts."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import posixpath
import re
from typing import Any, Mapping

from . import BaselineError
from sandbox.hosting.names import TARGET_PART_RE

DRIVER = "wordpress-mariadb-cold-v1"
# Default readiness command. Apply compares a manifest's guard_check with the
# host's ``hosting.site_baseline.guard_check`` (sandbox/config/host_guards.py);
# stored targets keep the command they were created with.
GUARD_CHECK = ("/usr/local/bin/miu-site", "guard-status", "--json")
_GUARD_ARG = re.compile(r"[A-Za-z0-9._/=:,@+-]{1,256}\Z")
BASELINE_SCOPE = ("database", "wp-content", "wp-config.php")
MAX_GENERATION = 9007199254740991
_NAME = re.compile(r"^[a-z][a-z0-9-]{0,47}$")
_REQUEST_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")
_INCARNATION = re.compile(r"^i-[0-9a-f]{32}$")
_COPY_ID = re.compile(r"^[0-9a-f]{8}$")
_DIGEST = re.compile(r"^[0-9a-f]{64}$")
_COMPOSE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}\Z")
_STACK_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,62}\Z")


def _fail(message: str) -> None:
    raise BaselineError("baseline_request_invalid", message)


def _closed(value: Any, fields: set[str], label: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping) or set(value) != fields:
        _fail(f"{label} must contain exactly {', '.join(sorted(fields))}")
    return value


def _compose_name(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value or not _COMPOSE.fullmatch(value):
        _fail(f"{label} must be a nonempty Compose name")
    return value


def validate_request_id(value: Any) -> str:
    if not isinstance(value, str) or not _REQUEST_ID.fullmatch(value):
        _fail("request_id is invalid")
    return value


def validate_stack_name(name) -> str:
    if not isinstance(name, str) or not _STACK_NAME.fullmatch(name):
        _fail("stack name is invalid")
    return name


def validate_snapshot_name(name) -> str:
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        _fail("snapshot name is invalid")
    return name


def validate_target_identity(*, name, project, environment, incarnation, copy_id) -> None:
    validate_stack_name(name)
    for value in (project, environment):
        if not isinstance(value, str) or len(value) > 128 or not TARGET_PART_RE.fullmatch(value):
            _fail("target component is invalid")
    if not isinstance(incarnation, str) or not _INCARNATION.fullmatch(incarnation):
        _fail("incarnation is invalid")
    if not isinstance(copy_id, str) or not _COPY_ID.fullmatch(copy_id):
        _fail("copy_id is invalid")


@dataclass(frozen=True)
class OwnerWriterRequest:
    """Original owner job scope; distinct from a baseline or credential grant."""
    name: str
    project: str
    environment: str
    incarnation: str
    copy_id: str
    action: str
    request_id: str

    def __post_init__(self):
        validate_target_identity(name=self.name, project=self.project, environment=self.environment,
                                incarnation=self.incarnation, copy_id=self.copy_id)
        validate_request_id(self.request_id)
        if type(self.action) is not str or self.action not in {'apply', 'exec', 'login', 'destroy', 'heal'}:
            _fail('unsupported owner writer action')


@dataclass(frozen=True)
class Capability:
    version: int
    driver: str
    wordpress_service: str
    wordpress_volume: str
    database_service: str
    database_volume: str
    writers: tuple[str, ...]
    guard_check: tuple[str, ...] = GUARD_CHECK

    def __post_init__(self) -> None:
        if type(self.writers) is not tuple or type(self.guard_check) is not tuple:
            _fail("capability collections must be immutable tuples")
        self._values(self.as_mapping())

    @classmethod
    def parse(cls, value: Any) -> "Capability":
        return cls(*cls._values(value))

    @staticmethod
    def _values(value: Any) -> tuple:
        doc = _closed(value, {"version", "driver", "wordpress", "database", "writers", "guard_check"}, "capability")
        if type(doc["version"]) is not int or doc["version"] != 1 or doc["driver"] != DRIVER:
            _fail("unsupported baseline capability version or driver")
        wp = _closed(doc["wordpress"], {"service", "volume"}, "wordpress")
        db = _closed(doc["database"], {"service", "volume"}, "database")
        ws, wv = _compose_name(wp["service"], "wordpress service"), _compose_name(wp["volume"], "wordpress volume")
        ds, dv = _compose_name(db["service"], "database service"), _compose_name(db["volume"], "database volume")
        writers = doc["writers"]
        if not isinstance(writers, (list, tuple)) or not writers or any(not isinstance(x, str) or not x for x in writers):
            _fail("writers must be a nonempty list of service names")
        for writer in writers:
            _compose_name(writer, "writer service")
        if len(set(writers)) != len(writers) or ws == ds or wv == dv or ws not in writers:
            _fail("services and volumes must be distinct and writers must include wordpress")
        guard = doc["guard_check"]
        if (not isinstance(guard, (list, tuple)) or not 1 <= len(guard) <= 16
                or any(not isinstance(arg, str) or not _GUARD_ARG.fullmatch(arg) for arg in guard)
                or not guard[0].startswith("/") or guard[0] == "/"
                or posixpath.normpath(guard[0]) != guard[0]):
            _fail("guard_check must be an argv list that starts with an absolute program path")
        return (1, DRIVER, ws, wv, ds, dv, tuple(writers), tuple(guard))

    def as_mapping(self) -> dict[str, Any]:
        return {"version": self.version, "driver": self.driver,
                "wordpress": {"service": self.wordpress_service, "volume": self.wordpress_volume},
                "database": {"service": self.database_service, "volume": self.database_volume},
                "writers": list(self.writers), "guard_check": list(self.guard_check)}


@dataclass(frozen=True)
class GuardEvidence:
    ok: bool
    installed: bool
    active: bool
    configured: bool
    policy_digest: str

    def __post_init__(self) -> None:
        self._values({key: getattr(self, key) for key in
                     ("ok", "installed", "active", "configured", "policy_digest")})

    @classmethod
    def parse(cls, value: Any) -> "GuardEvidence":
        return cls(*cls._values(value))

    @staticmethod
    def _values(value: Any) -> tuple:
        doc = _closed(value, {"ok", "installed", "active", "configured", "policy_digest"}, "guard evidence")
        if any(doc[k] is not True for k in ("ok", "installed", "active", "configured")) or not isinstance(doc["policy_digest"], str) or not _DIGEST.fullmatch(doc["policy_digest"]):
            _fail("guard evidence is not ready or has an invalid policy digest")
        return (True, True, True, True, doc["policy_digest"])


@dataclass(frozen=True)
class SafetyProjection:
    current_generation: int | None
    fenced: bool

    def __post_init__(self) -> None:
        self._values(self.current_generation, self.fenced)

    @classmethod
    def parse(cls, current_generation: Any, fenced: Any) -> "SafetyProjection":
        return cls(*cls._values(current_generation, fenced))

    @staticmethod
    def _values(current_generation: Any, fenced: Any) -> tuple:
        if type(fenced) is not bool:
            _fail("fenced must be a boolean")
        if current_generation is None:
            if fenced is not True:
                _fail("unknown generation requires a fenced projection")
        elif type(current_generation) is not int or not 1 <= current_generation <= MAX_GENERATION:
            _fail("current_generation must be a safe positive JSON integer")
        return (current_generation, fenced)


@dataclass(frozen=True)
class BaselineRequest:
    endpoint_kind: str
    endpoint_id: str
    remote: str | None
    name: str
    project: str
    environment: str
    incarnation: str
    copy_id: str
    action: str
    snapshot: str
    request_id: str

    def __post_init__(self) -> None:
        self._values(self.canonical_mapping())

    @classmethod
    def parse(cls, value: Any) -> "BaselineRequest":
        return cls(*cls._values(value))

    @staticmethod
    def _values(value: Any) -> tuple:
        fields = {"endpoint", "remote", "name", "project", "environment", "incarnation", "copy_id", "action", "snapshot", "request_id"}
        doc = _closed(value, fields, "baseline request")
        ep = _closed(doc["endpoint"], {"kind", "id"}, "endpoint")
        kind, eid = ep["kind"], ep["id"]
        if (not isinstance(kind, str) or kind not in ("local", "remote")
                or not isinstance(eid, str)
                or (kind == "local" and not re.fullmatch(r"local-[0-9a-f]{24}", eid))
                or (kind == "remote" and not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", eid))):
            _fail("endpoint kind or id is invalid")
        remote = doc["remote"]
        if (kind == "local" and remote is not None) or (kind == "remote" and remote != eid):
            _fail("remote metadata does not match endpoint kind")
        validate_target_identity(**{key: doc[key] for key in
                                   ("name", "project", "environment", "incarnation", "copy_id")})
        validate_snapshot_name(doc["snapshot"])
        if doc["action"] not in ("snapshot", "reset"): _fail("action must be snapshot or reset")
        validate_request_id(doc["request_id"])
        return (kind, eid, remote, doc["name"], doc["project"], doc["environment"], doc["incarnation"], doc["copy_id"], doc["action"], doc["snapshot"], doc["request_id"])

    def canonical_mapping(self) -> dict[str, Any]:
        return {"endpoint": {"kind": self.endpoint_kind, "id": self.endpoint_id}, "remote": self.remote,
                "name": self.name, "project": self.project, "environment": self.environment,
                "incarnation": self.incarnation, "copy_id": self.copy_id, "action": self.action,
                "snapshot": self.snapshot, "request_id": self.request_id}

    @property
    def canonical_digest(self) -> str:
        encoded = json.dumps(self.canonical_mapping(), sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()
