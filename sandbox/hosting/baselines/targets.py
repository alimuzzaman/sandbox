"""Host-recorded baseline targets; controller paths never become host authority."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import PurePosixPath
import re
import time

from . import BaselineError
from .models import Capability, validate_request_id, validate_target_identity
from .repository import BaselineRepository
from sandbox.hosting.endpoints.authority import CanonicalTarget
from sandbox.hosting.endpoints.local import require_current
from sandbox.hosting.endpoints.models import OwnerLocal
from sandbox.hosting.lifetime import hoststore


def _fail(message):
    raise BaselineError("baseline_target_invalid", message)


def capability_digest(capability: Capability) -> str:
    return hashlib.sha256(json.dumps(capability.as_mapping(), sort_keys=True,
                                    separators=(",", ":")).encode()).hexdigest()


@dataclass(frozen=True)
class LoginDeclaration:
    user: str
    service: str
    container_path: str
    ttl_seconds: int
    request_path: str

    def __post_init__(self):
        if (not isinstance(self.user, str) or not 1 <= len(self.user) <= 60
                or any(not 33 <= ord(char) <= 126 for char in self.user)
                or not isinstance(self.service, str)
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", self.service)
                or not isinstance(self.container_path, str)
                or not re.fullmatch(r"/var/www/html/wp-content/mu-plugins/[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\.php",
                                    self.container_path)
                or type(self.ttl_seconds) is not int or not 60 <= self.ttl_seconds <= 3600
                or not isinstance(self.request_path, str) or not self.request_path.startswith("/")
                or ".." in PurePosixPath(self.request_path).parts
                or any(char in self.request_path for char in "?#\r\n\0")):
            _fail("unsupported WordPress autologin declaration")

    def as_mapping(self):
        return {key: getattr(self, key) for key in
                ("user", "service", "container_path", "ttl_seconds", "request_path")}

    @classmethod
    def parse(cls, value):
        if type(value) is not dict or set(value) != {"user", "service", "container_path", "ttl_seconds", "request_path"}:
            _fail("invalid recorded autologin declaration")
        return cls(**value)


@dataclass(frozen=True)
class HostedSiteTarget:
    project: str
    environment: str
    name: str
    copy_id: str
    incarnation: str
    capability: Capability
    owner_digest: str
    runtime_revision: str
    services: tuple[str, ...]
    init_services: tuple[str, ...]
    loopback_port: int
    hostnames: tuple[str, ...]
    autologin: LoginDeclaration | None
    health_path: str
    health_statuses: tuple[int, ...]
    source_revision: str
    manifest_digest: str
    request_id: str
    job_id: str
    state: str = "pending"

    def __post_init__(self):
        validate_target_identity(name=self.name, project=self.project, environment=self.environment,
                                 incarnation=self.incarnation, copy_id=self.copy_id)
        validate_request_id(self.request_id)
        if (type(self.capability) is not Capability
                or not isinstance(self.owner_digest, str)
                or not re.fullmatch(r"sha256:[0-9a-f]{64}", self.owner_digest)
                or not isinstance(self.runtime_revision, str)
                or not re.fullmatch(r"[0-9a-f]{24}", self.runtime_revision)
                or type(self.services) is not tuple or type(self.init_services) is not tuple
                or len(set(self.services)) != len(self.services)
                or len(set(self.init_services)) != len(self.init_services)
                or set(self.services) != set(self.capability.writers) | {self.capability.database_service}
                or not set(self.init_services) <= set(self.capability.writers) - {self.capability.wordpress_service}
                or type(self.loopback_port) is not int or not 1024 <= self.loopback_port <= 65535
                or type(self.hostnames) is not tuple or not self.hostnames
                or len(set(self.hostnames)) != len(self.hostnames)
                or any(not isinstance(host, str) or len(host) > 253
                       or any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", part)
                              for part in host.split(".")) for host in self.hostnames)
                or (self.autologin is not None and (type(self.autologin) is not LoginDeclaration
                    or self.autologin.service != self.capability.wordpress_service))
                or not isinstance(self.health_path, str) or not self.health_path.startswith("/")
                or any(char in self.health_path for char in "?#\r\n\0")
                or ".." in PurePosixPath(self.health_path).parts
                or type(self.health_statuses) is not tuple or not self.health_statuses
                or any(type(status) is not int or not 200 <= status <= 399 for status in self.health_statuses)
                or not isinstance(self.source_revision, str) or not re.fullmatch(r"[0-9a-f]{40}", self.source_revision)
                or not isinstance(self.manifest_digest, str)
                or not re.fullmatch(r"sha256:[0-9a-f]{64}", self.manifest_digest)
                or not isinstance(self.job_id, str) or not 1 <= len(self.job_id) <= 128
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]*", self.job_id)
                or self.state not in {"pending", "ready", "retired"}):
            _fail("invalid host-recorded site target")

    @property
    def capability_digest(self):
        return capability_digest(self.capability)

    @property
    def compose_project(self):
        return hoststore.compose_project_for(self.project, self.environment)

    def as_mapping(self):
        value = {key: getattr(self, key) for key in (
            "project", "environment", "name", "copy_id", "incarnation", "owner_digest", "runtime_revision",
            "loopback_port", "health_path", "source_revision", "manifest_digest", "request_id", "job_id", "state")}
        value.update(schema_version=1, capability=self.capability.as_mapping(), services=list(self.services),
                     init_services=list(self.init_services), hostnames=list(self.hostnames),
                     health_statuses=list(self.health_statuses),
                     autologin=self.autologin.as_mapping() if self.autologin is not None else None)
        return value

    @classmethod
    def parse(cls, value):
        fields = {"schema_version", "project", "environment", "name", "copy_id", "incarnation", "capability",
                  "owner_digest", "runtime_revision", "services", "init_services", "loopback_port", "hostnames",
                  "autologin", "health_path", "health_statuses", "source_revision", "manifest_digest",
                  "request_id", "job_id", "state"}
        if type(value) is not dict or set(value) != fields or type(value["schema_version"]) is not int or value["schema_version"] != 1:
            _fail("invalid host target schema")
        kwargs = {key: item for key, item in value.items() if key != "schema_version"}
        kwargs["capability"] = Capability.parse(value["capability"])
        kwargs["autologin"] = None if value["autologin"] is None else LoginDeclaration.parse(value["autologin"])
        for key in ("services", "init_services", "hostnames", "health_statuses"):
            if type(value[key]) is not list:
                _fail("invalid host target collection")
            kwargs[key] = tuple(value[key])
        return cls(**kwargs)

    def fixed_identity(self):
        value = self.as_mapping()
        for key in ("source_revision", "manifest_digest", "request_id", "job_id", "state"):
            del value[key]
        return value


class HostedTargetRepository:
    def __init__(self, owner: OwnerLocal):
        require_current(owner)
        self.owner = owner

    def lifetime(self, project: str, environment: str) -> dict:
        target = CanonicalTarget.for_owner(self.owner, project, environment)
        require_current(self.owner)
        try:
            record = hoststore.Store(self.owner.home).peek_owned(
                hoststore.compose_project_for(target.project, target.environment), int(time.time()), uid=self.owner.uid)
        except (OSError, hoststore.StoreRefusal):
            raise BaselineError("baseline_target_unknown", "host lifetime authority is unavailable") from None
        if (record.get("kind") != "stack" or record.get("state") != "active"
                or not isinstance(record.get("baseline_binding"), dict)):
            _fail("host has no active baseline-bound copy")
        return record

    def storage(self, project: str, environment: str) -> BaselineRepository:
        lifetime = self.lifetime(project, environment)
        return BaselineRepository(self.owner, CanonicalTarget.for_owner(self.owner, project, environment),
                                  lifetime["baseline_binding"]["incarnation"])

    def require(self, project: str, environment: str, *, ready: bool = True) -> HostedSiteTarget:
        storage = self.storage(project, environment)
        value = storage.read_target()
        if value is None:
            raise BaselineError("baseline_target_unknown", "host target has not been published")
        record = HostedSiteTarget.parse(value)
        self.validate(record)
        if ready and record.state != "ready":
            raise BaselineError("baseline_target_unready", "host target is not ready")
        return record

    def validate(self, record: HostedSiteTarget) -> None:
        lifetime = self.lifetime(record.project, record.environment)
        binding = lifetime["baseline_binding"]
        if (record.owner_digest != self.owner.authority_digest or record.runtime_revision != self.owner.revision
                or (record.name, record.copy_id, record.incarnation, record.capability_digest) !=
                   (lifetime.get("slug"), lifetime.get("copy_id"), binding["incarnation"], binding["capability_digest"])):
            _fail("host target owner, copy or installed authority changed")

    def prepare(self, record: HostedSiteTarget) -> None:
        """Create-only bootstrap metadata; no runtime or ingress permission."""
        self.validate(record)
        if record.state != "pending":
            _fail("initial host target must be pending")
        storage = self.storage(record.project, record.environment)
        with storage.writer():
            previous = storage.read_target()
            if previous is not None:
                old = HostedSiteTarget.parse(previous)
                if old.fixed_identity() != record.fixed_identity() or old.state == "retired":
                    _fail("host target identity cannot be replaced")
                if old.state == "pending" and old.as_mapping() != record.as_mapping():
                    raise BaselineError("baseline_target_fenced", "another bootstrap request is retained")
                return
            storage.commit_target(record.as_mapping())

    def publish(self, record: HostedSiteTarget, *, gate, token: str) -> None:
        """The live gate owns the canonical actor lock and full writer intent."""
        self.validate(record)
        gate.require_quiesced(token)
        if (gate.repository.target != CanonicalTarget.for_owner(self.owner, record.project, record.environment)
                or gate.repository.incarnation != record.incarnation):
            _fail("target publication belongs to another gate")
        old = HostedSiteTarget.parse(gate.repository.read_target())
        if old.fixed_identity() != record.fixed_identity():
            _fail("host target fixed identity cannot change")
        gate.repository.commit_target(record.as_mapping())


def target_from_apply(owner: OwnerLocal, validated: dict, runtime: dict, *,
                      incarnation: str, copy_id: str, request_id: str, job_id: str,
                      source_revision: str, manifest_digest: str) -> HostedSiteTarget:
    capability = Capability.parse(validated.get("site_baseline"))
    # A new target may only carry this host's readiness command, whatever built
    # ``validated``; stored targets keep theirs (HostedSiteTarget.parse).
    from sandbox.core._hosting import HostingRefusal, require_host_guard_check
    try:
        require_host_guard_check(capability.guard_check, creating=True)
    except HostingRefusal as exc:
        _fail(exc.detail)
    compose = validated["compose"]
    login = validated.get("autologin")
    if login is not None:
        login = LoginDeclaration.parse({**login, "service": login.get("service") or compose["service"]})
    return HostedSiteTarget(
        validated["project"], validated["environment"], validated["stack"]["slug"], copy_id, incarnation,
        capability, owner.authority_digest, owner.revision,
        tuple(sorted({compose["service"], *compose.get("background_services", []), *compose.get("init_services", [])})),
        tuple(compose.get("init_services", [])), runtime["loopback_port"],
        tuple(sorted(route["hostname"] for route in validated["routes"])), login,
        runtime["healthcheck"]["path"], tuple(runtime["healthcheck"]["statuses"]),
        source_revision, manifest_digest, request_id, job_id)
