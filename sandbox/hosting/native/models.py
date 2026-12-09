"""Runtime-neutral record of one natively hosted target.

A native target is keyed like a Compose target (``project``/``environment``, with
its incarnation) but names native services instead of containers:

* ``rexenv-site``: a site in Sandbox's own RexEnv instance. Sandbox created it, so
  Sandbox may stop, start and delete it, and only on a ``site_id`` match.
* ``upstream``: a loopback service someone else runs (the setup repo's Hub, for
  example). Sandbox routes to it and probes it, and never starts, stops or deletes it.
* ``login-gate``: ``sandbox-login@<target>.service``, the login runtime as a
  systemd unit on ``target_port + 3000``.

Parsing is strict and fails closed: unknown keys, wrong types, non-loopback
upstreams, unsafe paths and duplicate names are all refused. The record lives in
Sandbox's own target store only; the host's ``hosting.native.forbidden_roots``
(another tenant's data) are refused outright.
"""
from __future__ import annotations

import json
import posixpath
import re
import urllib.parse
from dataclasses import dataclass
from typing import Mapping

RECORD_SCHEMA = "sandbox.native-target.v1"
RUNTIME_KIND = "native"

KIND_REXENV_SITE = "rexenv-site"
KIND_UPSTREAM = "upstream"
KIND_LOGIN_GATE = "login-gate"
SERVICE_KINDS = (KIND_REXENV_SITE, KIND_UPSTREAM, KIND_LOGIN_GATE)

# Same offset as the Compose gate (login_service.GATE_PORT_OFFSET).
LOGIN_PORT_OFFSET = 3000
MIN_TARGET_PORT = 1024
MAX_TARGET_PORT = 65535 - LOGIN_PORT_OFFSET
PHP_VERSIONS = ("7.4", "8.0", "8.1", "8.2", "8.3", "8.4", "8.5")
LOOPBACK_HOST = "127.0.0.1"

_TARGET_PART = re.compile(r"[a-z0-9][a-z0-9-]{0,62}\Z")
_TARGET_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,126}\Z")
_INCARNATION = re.compile(r"inc_[0-9a-f]{32}\Z")
_SERVICE_NAME = re.compile(r"[a-z][a-z0-9-]{0,31}\Z")
_NATIVE_NAME = re.compile(r"sb-[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.rex\Z")
_SITE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z")
_PATH = re.compile(r"/[A-Za-z0-9._/-]*\Z")
_HOST_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z")

_RECORD_KEYS = {"schema", "project", "environment", "target_name", "incarnation_id", "runtime_kind",
                "target_port", "login_port", "services", "routes"}
_KIND_KEYS = {
    KIND_REXENV_SITE: ("native_name", "site_id", "wp_dir", "php_version"),
    KIND_UPSTREAM: ("upstream_url", "health_path"),
    KIND_LOGIN_GATE: (),
}
_OPTIONAL_FIELDS = ("native_name", "site_id", "wp_dir", "php_version", "upstream_url", "health_path")
_ROUTE_KEYS = {"name", "hostname", "service", "path_prefix"}


class NativeHostingError(Exception):
    """A finite, named refusal; ``code`` is stable for callers."""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def _invalid(message: str) -> NativeHostingError:
    return NativeHostingError("native_target_invalid", message)


def _text(value: object, pattern: re.Pattern, where: str) -> str:
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise _invalid(f"{where} is missing or has unsupported characters")
    return value


def _port(value: object, low: int, high: int, where: str) -> int:
    if type(value) is not int or not low <= value <= high:
        raise _invalid(f"{where} must be an integer from {low} to {high}")
    return value


def login_port_for(target_port: int) -> int:
    return int(target_port) + LOGIN_PORT_OFFSET


def canonical_target_name(project: str, environment: str) -> str:
    return f"{project}-{environment}"


def login_unit_name(target_name: str) -> str:
    _text(target_name, _TARGET_NAME, "target_name")
    return f"sandbox-login@{target_name}.service"


def validate_target_name(value: object) -> str:
    return _text(value, _TARGET_NAME, "target_name")


def validate_wp_dir(value: object) -> str:
    """An absolute, normalised path at least three levels deep, outside the forbidden roots."""
    path = _text(value, _PATH, "wp_dir")
    parts = path.split("/")[1:]
    if (posixpath.normpath(path) != path or any(part in ("", ".", "..") for part in parts)
            or len(parts) < 3):
        raise _invalid("wp_dir must be a normalised absolute path at least three levels deep")
    from sandbox.config.host_guards import HostGuardConfigError, host_forbidden_roots
    try:
        roots = host_forbidden_roots()
    except HostGuardConfigError as exc:
        raise _invalid(str(exc)) from None
    for root in roots:
        if path == root or path.startswith(root + "/"):
            raise _invalid(f"wp_dir may not be under {root}")
    return path


def validate_upstream_url(value: object) -> tuple[str, int]:
    """``http://127.0.0.1:<port>`` exactly; returns the URL and its port."""
    if not isinstance(value, str) or any(ch.isspace() or ord(ch) < 32 for ch in value):
        raise _invalid("upstream_url must be http://127.0.0.1:<port>")
    try:
        parts = urllib.parse.urlsplit(value)
        port = parts.port
    except ValueError:
        raise _invalid("upstream_url must be http://127.0.0.1:<port>") from None
    if (parts.scheme != "http" or parts.hostname != LOOPBACK_HOST or parts.username is not None
            or parts.password is not None or parts.netloc != f"{LOOPBACK_HOST}:{port}"
            or parts.path not in ("", "/") or parts.query or parts.fragment
            or "?" in value or "#" in value or port is None or not 1 <= port <= 65535):
        raise _invalid("upstream_url must be http://127.0.0.1:<port>")
    return f"http://{LOOPBACK_HOST}:{port}", port


def validate_http_path(value: object, where: str) -> str:
    path = _text(value, _PATH, where)
    if "//" in path or any(part in (".", "..") for part in path.split("/")):
        raise _invalid(f"{where} may not contain empty, '.' or '..' segments")
    return path


def _hostname(value: object) -> str:
    if not isinstance(value, str) or len(value) > 253:
        raise _invalid("route hostname is not a lowercase DNS name")
    labels = value.split(".")
    if len(labels) < 2 or not all(_HOST_LABEL.fullmatch(label) for label in labels):
        raise _invalid("route hostname is not a lowercase DNS name")
    return value


@dataclass(frozen=True)
class NativeServiceSpec:
    name: str
    kind: str
    native_name: str | None = None
    site_id: str | None = None
    wp_dir: str | None = None
    php_version: str | None = None
    upstream_url: str | None = None
    health_path: str | None = None

    def __post_init__(self):
        _text(self.name, _SERVICE_NAME, "service name")
        if self.kind not in SERVICE_KINDS:
            raise _invalid(f"service {self.name} has unknown kind")
        allowed = _KIND_KEYS[self.kind]
        for field in _OPTIONAL_FIELDS:
            if field not in allowed and getattr(self, field) is not None:
                raise _invalid(f"service {self.name} ({self.kind}) may not set {field}")
        if self.kind == KIND_REXENV_SITE:
            _text(self.native_name, _NATIVE_NAME, f"service {self.name} native_name")
            if self.site_id is not None:
                _text(self.site_id, _SITE_ID, f"service {self.name} site_id")
            validate_wp_dir(self.wp_dir)
            if self.php_version not in PHP_VERSIONS:
                raise _invalid(f"service {self.name} php_version must be one of {', '.join(PHP_VERSIONS)}")
        elif self.kind == KIND_UPSTREAM:
            url, _port_number = validate_upstream_url(self.upstream_url)
            if url != self.upstream_url:
                raise _invalid(f"service {self.name} upstream_url must be written as {url}")
            validate_http_path(self.health_path, f"service {self.name} health_path")

    @property
    def upstream_port(self) -> int | None:
        if self.kind != KIND_UPSTREAM:
            return None
        return validate_upstream_url(self.upstream_url)[1]

    def to_json(self) -> dict:
        data = {"name": self.name, "kind": self.kind}
        for field in _KIND_KEYS[self.kind]:
            data[field] = getattr(self, field)
        return data

    @classmethod
    def from_json(cls, data: object) -> "NativeServiceSpec":
        if not isinstance(data, dict):
            raise _invalid("each service must be an object")
        kind = data.get("kind")
        if kind not in SERVICE_KINDS:
            raise _invalid("service kind must be one of " + ", ".join(SERVICE_KINDS))
        expected = {"name", "kind", *_KIND_KEYS[kind]}
        if set(data) != expected:
            raise _invalid(f"a {kind} service has exactly the keys {', '.join(sorted(expected))}")
        return cls(**data)


@dataclass(frozen=True)
class NativeRouteSpec:
    name: str
    hostname: str
    service: str
    path_prefix: str = "/"

    def __post_init__(self):
        _text(self.name, _SERVICE_NAME, "route name")
        _hostname(self.hostname)
        _text(self.service, _SERVICE_NAME, f"route {self.name} service")
        validate_http_path(self.path_prefix, f"route {self.name} path_prefix")

    def to_json(self) -> dict:
        return {"name": self.name, "hostname": self.hostname, "service": self.service,
                "path_prefix": self.path_prefix}

    @classmethod
    def from_json(cls, data: object) -> "NativeRouteSpec":
        if not isinstance(data, dict) or set(data) != _ROUTE_KEYS:
            raise _invalid("a route has exactly the keys " + ", ".join(sorted(_ROUTE_KEYS)))
        return cls(**data)


@dataclass(frozen=True)
class NativeTargetRecord:
    project: str
    environment: str
    target_name: str
    incarnation_id: str
    target_port: int
    login_port: int | None
    services: tuple[NativeServiceSpec, ...]
    routes: tuple[NativeRouteSpec, ...] = ()
    runtime_kind: str = RUNTIME_KIND

    def __post_init__(self):
        _text(self.project, _TARGET_PART, "project")
        _text(self.environment, _TARGET_PART, "environment")
        validate_target_name(self.target_name)
        if self.target_name != canonical_target_name(self.project, self.environment):
            raise _invalid("target_name must be <project>-<environment>")
        _text(self.incarnation_id, _INCARNATION, "incarnation_id")
        if self.runtime_kind != RUNTIME_KIND:
            raise _invalid("runtime_kind must be native")
        _port(self.target_port, MIN_TARGET_PORT, MAX_TARGET_PORT, "target_port")
        if not isinstance(self.services, tuple) or not self.services \
                or not all(isinstance(item, NativeServiceSpec) for item in self.services):
            raise _invalid("services must be a non-empty tuple of NativeServiceSpec")
        if not isinstance(self.routes, tuple) \
                or not all(isinstance(item, NativeRouteSpec) for item in self.routes):
            raise _invalid("routes must be a tuple of NativeRouteSpec")
        names = [service.name for service in self.services]
        if len(set(names)) != len(names):
            raise _invalid("service names must be unique")
        route_names = [route.name for route in self.routes]
        if len(set(route_names)) != len(route_names):
            raise _invalid("route names must be unique")
        bindings = [(route.hostname, route.path_prefix) for route in self.routes]
        if len(set(bindings)) != len(bindings):
            raise _invalid("two routes claim the same hostname and path_prefix")
        for route in self.routes:
            if route.service not in names:
                raise _invalid(f"route {route.name} names unknown service {route.service}")
        gates = [service for service in self.services if service.kind == KIND_LOGIN_GATE]
        if len(gates) > 1:
            raise _invalid("a target runs at most one login-gate")
        if gates:
            if self.login_port != login_port_for(self.target_port):
                raise _invalid("login_port must be target_port + 3000 when a login-gate is declared")
        elif self.login_port is not None:
            raise _invalid("login_port is set only when a login-gate is declared")
        sites = [service for service in self.services if service.kind == KIND_REXENV_SITE]
        for field in ("native_name", "wp_dir"):
            values = [getattr(service, field) for service in sites]
            if len(set(values)) != len(values):
                raise _invalid(f"two rexenv-site services share a {field}")
        for service in self.services:
            if self.login_port is not None and service.upstream_port == self.login_port:
                raise _invalid(f"upstream {service.name} uses the login gate's port")

    @property
    def key(self) -> str:
        return f"{self.project}/{self.environment}"

    @property
    def login_unit(self) -> str | None:
        return login_unit_name(self.target_name) if self.login_gate() else None

    def service(self, name: str) -> NativeServiceSpec | None:
        return next((item for item in self.services if item.name == name), None)

    def services_of(self, kind: str) -> tuple[NativeServiceSpec, ...]:
        return tuple(item for item in self.services if item.kind == kind)

    def login_gate(self) -> NativeServiceSpec | None:
        gates = self.services_of(KIND_LOGIN_GATE)
        return gates[0] if gates else None

    def to_json(self) -> dict:
        return {
            "schema": RECORD_SCHEMA,
            "project": self.project,
            "environment": self.environment,
            "target_name": self.target_name,
            "incarnation_id": self.incarnation_id,
            "runtime_kind": self.runtime_kind,
            "target_port": self.target_port,
            "login_port": self.login_port,
            "services": [item.to_json() for item in self.services],
            "routes": [item.to_json() for item in self.routes],
        }

    @classmethod
    def from_json(cls, data: object) -> "NativeTargetRecord":
        if not isinstance(data, Mapping):
            raise _invalid("the record must be an object")
        if set(data) != _RECORD_KEYS:
            missing = sorted(_RECORD_KEYS - set(data))
            extra = sorted(set(data) - _RECORD_KEYS)
            raise _invalid(f"record keys differ (missing {missing}, unknown {extra})")
        if data["schema"] != RECORD_SCHEMA:
            raise _invalid(f"schema must be {RECORD_SCHEMA}")
        if not isinstance(data["services"], list) or not isinstance(data["routes"], list):
            raise _invalid("services and routes must be lists")
        login_port = data["login_port"]
        if login_port is not None:
            _port(login_port, MIN_TARGET_PORT + LOGIN_PORT_OFFSET, 65535, "login_port")
        return cls(
            project=data["project"], environment=data["environment"],
            target_name=data["target_name"], incarnation_id=data["incarnation_id"],
            runtime_kind=data["runtime_kind"], target_port=data["target_port"],
            login_port=login_port,
            services=tuple(NativeServiceSpec.from_json(item) for item in data["services"]),
            routes=tuple(NativeRouteSpec.from_json(item) for item in data["routes"]),
        )

    def dumps(self) -> str:
        return json.dumps(self.to_json(), sort_keys=True, separators=(",", ":"))

    @classmethod
    def loads(cls, text: str) -> "NativeTargetRecord":
        try:
            data = json.loads(text)
        except (TypeError, ValueError):
            raise _invalid("the record is not JSON") from None
        return cls.from_json(data)
