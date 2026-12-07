"""Compile registered, committed Compose metadata without granting execution.

No values are loaded, files staged or effects performed here. The dispatcher
must hold the real source/target authority when staging these measured bytes.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import math
import os
from pathlib import Path
import re

from .application import RuntimeAction, RuntimeEnvironmentConsumer, _path, _slot, _yaml
from .models import CredentialIntent
from .resolver import (MAX_MANIFEST_BYTES, RegisteredCredentialResolver,
                       ResolutionError, _digest, _file, _observation, _relative)


_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,62}\Z")
_PART = re.compile(r"[a-z0-9][a-z0-9-]{0,63}\Z")
_CONSUMER = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.:@+-]{0,127}\Z")
_IMAGE = re.compile(r"[a-z0-9][a-z0-9./:_-]*@sha256:[0-9a-f]{64}\Z")
_REFERENCE = re.compile(r"\$\{([A-Z][A-Z0-9_]{0,127})\}")
_ENVIRONMENT_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}\Z")
_CONDITIONS = frozenset({"service_started", "service_healthy", "service_completed_successfully"})
_SERVICE_FIELDS = frozenset({
    "image", "environment", "command", "entrypoint", "restart", "working_dir",
    "user", "init", "read_only", "healthcheck", "ports", "expose", "labels",
    "volumes", "networks", "depends_on", "hostname", "domainname", "dns",
    "dns_search", "dns_opt", "extra_hosts", "logging", "stop_grace_period",
    "stop_signal", "tmpfs", "ulimits", "cpus", "mem_limit", "mem_reservation",
    "pids_limit", "shm_size", "security_opt", "cap_drop", "privileged", "pid",
    "ipc", "network_mode",
})


def _invalid(code="credential_runtime_registration_invalid"):
    raise ResolutionError(code)


@dataclass(frozen=True, slots=True)
class RuntimeRecipientPlan:
    """Measured nonsecret bytes and DAG metadata, never a writer grant."""
    consumer_id: str
    service: str
    image: str
    slot_names: tuple[str, ...]
    dependencies: tuple[tuple[str, str], ...]
    ready_condition: str
    compose_project: str
    compose_file: Path
    compose_digest: str
    compose_bytes: bytes = field(repr=False)
    owner_uid: int
    engine_socket: Path

    def consumer(self, intent: CredentialIntent) -> RuntimeEnvironmentConsumer:
        """Bind only a full authenticated intent with exact destination mappings."""
        if type(intent) is not CredentialIntent:
            _invalid("credential_runtime_intent_invalid")
        action = RuntimeAction(
            compose_file=self.compose_file, compose_digest=self.compose_digest,
            compose_project=self.compose_project, service=self.service, image=self.image,
            engine_socket=self.engine_socket, slot_names=self.slot_names,
            owner_uid=self.owner_uid, original_deadline=intent.requested_deadline,
            ready_condition=self.ready_condition,
        )
        consumer = RuntimeEnvironmentConsumer(intent.intent_digest(), action, self.consumer_id)
        if not consumer.matches(intent):
            _invalid("credential_runtime_mapping_changed")
        return consumer


def _dependencies(service, services, name):
    raw = service.get("depends_on", {})
    if type(raw) is list:
        if len(raw) > 128 or any(not isinstance(item, str) for item in raw) or len(set(raw)) != len(raw):
            _invalid()
        entries = [(item, "service_started") for item in raw]
    elif type(raw) is dict and len(raw) <= 128:
        entries = []
        for dependency, options in raw.items():
            if (type(options) is not dict or set(options) - {"condition", "required", "restart"}
                    or options.get("required", True) is not True
                    or options.get("restart", False) is not False):
                _invalid()
            condition = options.get("condition", "service_started")
            if not isinstance(condition, str) or condition not in _CONDITIONS:
                _invalid()
            entries.append((dependency, condition))
    else:
        _invalid()
    if any(not isinstance(item, str) or item not in services or item == name for item, _ in entries):
        _invalid("credential_runtime_dependency_invalid")
    return tuple(sorted(entries))


def _environment(raw):
    if type(raw) is dict:
        result = dict(raw)
    elif type(raw) is list and len(raw) <= 256:
        result = {}
        for item in raw:
            if not isinstance(item, str) or "=" not in item:
                _invalid()
            key, value = item.split("=", 1)
            if key in result:
                _invalid()
            result[key] = value
    else:
        _invalid()
    if (len(result) > 256
            or any(not isinstance(key, str) or _ENVIRONMENT_NAME.fullmatch(key) is None
                   or type(value) not in (str, int, float)
                   or (type(value) is float and not math.isfinite(value))
                   for key, value in result.items())):
        _invalid()
    return result


def _substitute(value, parameters, *, depth=0, _budget=None):
    if _budget is None:
        _budget = [0]
    if depth > 32:
        _invalid()
    if isinstance(value, str):
        if len(value) > 65536 or "\x00" in value:
            _invalid()
        output_size = len(value)
        def replace(match):
            nonlocal output_size
            if match[1] not in parameters:
                _invalid("credential_runtime_parameter_unresolved")
            replacement = parameters[match[1]]
            output_size += len(replacement) - len(match[0])
            if output_size > 65536:
                _invalid("credential_runtime_parameters_invalid")
            return replacement
        # Removing references first distinguishes permitted ${NAME} from every
        # fallback, shell expansion, escaped dollar and ambient variable form.
        if "$" in _REFERENCE.sub("", value):
            _invalid("credential_runtime_parameter_unresolved")
        expanded = _REFERENCE.sub(replace, value)
        _budget[0] += len(expanded.encode("utf-8"))
        if _budget[0] > MAX_MANIFEST_BYTES:
            _invalid("credential_runtime_parameters_invalid")
        return expanded
    if type(value) is dict:
        result = {}
        for key, item in value.items():
            if not isinstance(key, str) or "$" in key or "\x00" in key:
                _invalid()
            _budget[0] += len(key.encode("utf-8"))
            if _budget[0] > MAX_MANIFEST_BYTES:
                _invalid("credential_runtime_parameters_invalid")
            result[key] = _substitute(item, parameters, depth=depth + 1, _budget=_budget)
        return result
    if type(value) is list:
        return [_substitute(item, parameters, depth=depth + 1, _budget=_budget) for item in value]
    if value is None or type(value) in (bool, int):
        return value
    if type(value) is float and math.isfinite(value):
        return value
    _invalid()


def _resources(document):
    """Keep project-scoped named resources; refuse host-backed volume tricks."""
    volumes = document.get("volumes", {})
    networks = document.get("networks", {})
    for resources in (volumes, networks):
        if (type(resources) is not dict or len(resources) > 128
                or any(not isinstance(key, str) or _NAME.fullmatch(key) is None for key in resources)):
            _invalid()
    for options in volumes.values():
        if options is None:
            continue
        if (type(options) is not dict or set(options) - {"driver", "labels", "external"}
                or options.get("external", False) is not False
                or options.get("driver", "local") != "local"):
            _invalid("credential_runtime_mount_denied")
    for options in networks.values():
        if options is None:
            continue
        if (type(options) is not dict
                or set(options) - {"driver", "internal", "attachable", "enable_ipv6", "ipam", "labels", "external"}
                or options.get("external", False) is not False
                or options.get("driver", "bridge") != "bridge"):
            _invalid("credential_runtime_network_denied")
    return volumes, networks


def _mounts(service, volumes, networks):
    mounts = service.get("volumes", [])
    if type(mounts) is not list or len(mounts) > 128:
        _invalid()
    for mount in mounts:
        if isinstance(mount, str):
            parts = mount.split(":")
            if len(parts) == 1:
                source, target = None, parts[0]
            elif len(parts) in (2, 3):
                source, target = parts[:2]
                if len(parts) == 3 and parts[2] not in ("ro", "rw"):
                    _invalid()
            else:
                _invalid()
        elif type(mount) is dict:
            if (set(mount) - {"type", "source", "target", "read_only", "volume"}
                    or mount.get("type") != "volume"):
                _invalid("credential_runtime_mount_denied")
            source, target = mount.get("source"), mount.get("target")
            options = mount.get("volume", {})
            if type(options) is not dict or set(options) - {"nocopy"}:
                _invalid()
        else:
            _invalid()
        if (source is not None and (not isinstance(source, str) or source not in volumes)
                or not isinstance(target, str) or not target.startswith("/")
                or ".." in target.split("/") or target.endswith(".sock")
                or target in ("/run", "/var/run")):
            _invalid("credential_runtime_mount_denied")
    attached = service.get("networks", [])
    if type(attached) not in (list, dict) or len(attached) > 128:
        _invalid()
    if any(not isinstance(item, str) or item not in networks for item in attached):
        _invalid("credential_runtime_network_denied")
    if (service.get("privileged", False) is not False
            or service.get("pid", "private") != "private"
            or service.get("ipc", "private") != "private"
            or service.get("network_mode", "default") not in ("default", "none")
            or service.get("security_opt", []) not in ([], ["no-new-privileges:true"], ["no-new-privileges"])):
        _invalid("credential_runtime_custody_denied")


def compile_runtime_plan(*, owner, project, environment, name, source_root,
                         checkout_root, source_tree, consumer_id, raw) -> RuntimeRecipientPlan:
    """Resolve an exact server registration against its committed Compose blob.

    Arguments are resolver-owned metadata, never a transport request or path
    authority. The future compose_file deliberately need not exist yet.
    """
    required = {"kind", "compose_relative", "compose_digest", "service", "image", "slots"}
    if (type(raw) is not dict or set(raw) - required - {"parameters"} or not required <= set(raw)
            or raw["kind"] != "runtime_env" or not _digest(raw["compose_digest"])
            or not isinstance(consumer_id, str) or _CONSUMER.fullmatch(consumer_id) is None
            or any(not isinstance(part, str) or _PART.fullmatch(part) is None
                   for part in (project, environment, name))
            or not isinstance(raw["service"], str) or _NAME.fullmatch(raw["service"]) is None
            or not isinstance(raw["image"], str) or len(raw["image"]) > 512
            or _IMAGE.fullmatch(raw["image"]) is None
            or type(raw["slots"]) is not list or len(raw["slots"]) > 128
            or any(not _slot(slot) for slot in raw["slots"])
            or len(set(raw["slots"])) != len(raw["slots"])):
        _invalid()
    parameters = raw.get("parameters", {})
    if (type(parameters) is not dict or len(parameters) > 128
            or any(not _slot(key) or key in raw["slots"] or not isinstance(value, str)
                   or len(value.encode("utf-8")) > 4096 or "$" in value or "\x00" in value
                   for key, value in parameters.items())):
        _invalid("credential_runtime_parameters_invalid")
    if (not isinstance(source_tree, str)
            or re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", source_tree) is None):
        _invalid()
    if (not _path(source_root) or not _path(checkout_root)
            or source_root != source_root.resolve(strict=True)
            or checkout_root != checkout_root.resolve(strict=True)):
        _invalid("credential_artifact_path_unsafe")
    source_root.relative_to(checkout_root)
    relative = _relative(raw["compose_relative"])
    stream, before = _file(source_root, relative.as_posix(), limit=MAX_MANIFEST_BYTES)
    with stream:
        content = stream.read(MAX_MANIFEST_BYTES + 1)
        if (not content or len(content) > MAX_MANIFEST_BYTES
                or _observation(before) != _observation(os.fstat(stream.fileno()))
                or hashlib.sha256(content).hexdigest() != raw["compose_digest"]):
            _invalid("credential_runtime_compose_changed")
    resolver = RegisteredCredentialResolver(home=owner.home)
    entry = resolver._git(checkout_root, "--literal-pathspecs", "ls-tree", source_tree,
                          "--", relative.as_posix(), limit=4096)
    metadata, separator, entry_path = entry.partition("\t")
    fields = metadata.split(" ")
    # The common process runner redacts output. Reading blob text through it
    # would rewrite credential placeholders. Compare the Git object ID instead.
    algorithm = hashlib.sha1 if len(source_tree) == 40 else hashlib.sha256
    measured_blob = algorithm(b"blob " + str(len(content)).encode("ascii") + b"\0" + content).hexdigest()
    if (not separator or not entry_path or len(entry.splitlines()) != 1
            or len(fields) != 3 or fields[0] not in ("100644", "100755")
            or fields[1] != "blob" or fields[2] != measured_blob):
        _invalid("credential_runtime_compose_changed")
    document = _yaml(content)
    if (type(document) is not dict or set(document) - {"version", "name", "services", "volumes", "networks"}
            or type(document.get("services")) is not dict
            or not 1 <= len(document["services"]) <= 128):
        _invalid()
    services = document["services"]
    if (any(not isinstance(key, str) or _NAME.fullmatch(key) is None or type(value) is not dict
            for key, value in services.items()) or raw["service"] not in services):
        _invalid()
    dependencies = {key: _dependencies(value, services, key) for key, value in services.items()}
    service = dict(services[raw["service"]])
    if set(service) - _SERVICE_FIELDS or service.get("image") != raw["image"]:
        _invalid()
    settings = _environment(service.pop("environment", {}))
    slots = tuple(raw["slots"])
    if any(settings.get(slot) != "${" + slot + "}" for slot in slots):
        _invalid("credential_runtime_mapping_changed")
    literal_settings = _substitute({key: value for key, value in settings.items() if key not in slots}, parameters)
    service.pop("depends_on", None)
    service = _substitute(service, parameters)
    service["environment"] = dict(literal_settings, **{slot: "${" + slot + "}" for slot in slots})
    resources = _substitute({key: document[key] for key in ("volumes", "networks") if key in document}, parameters)
    volumes, networks = _resources(resources)
    _mounts(service, volumes, networks)
    required_conditions = {condition for entries in dependencies.values()
                           for dependency, condition in entries if dependency == raw["service"]}
    if {"service_healthy", "service_completed_successfully"} <= required_conditions:
        _invalid("credential_runtime_readiness_conflict")
    ready = ("service_healthy" if "service_healthy" in required_conditions else
             "service_completed_successfully" if "service_completed_successfully" in required_conditions
             else "service_started")
    if ready == "service_healthy":
        healthcheck = service.get("healthcheck")
        if (type(healthcheck) is not dict or healthcheck.get("disable", False) is not False
                or type(healthcheck.get("test")) is not list or len(healthcheck["test"]) < 2
                or healthcheck["test"][0] not in ("CMD", "CMD-SHELL")):
            _invalid("credential_runtime_healthcheck_required")
    from sandbox.hosting.destroy import compose_name
    compose_project = compose_name(project, environment)
    home, engine_socket, uid = owner.home, Path(owner.policy.engine_socket), owner.uid
    if (not _path(home) or not _path(engine_socket) or type(uid) is not int
            or uid != os.geteuid() or not _NAME.fullmatch(compose_project)):
        _invalid("credential_runtime_owner_invalid")
    compiled = json.dumps(dict(resources, services={raw["service"]: service}),
                          sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8") + b"\n"
    if len(compiled) > MAX_MANIFEST_BYTES:
        _invalid()
    destination = home / "runtime" / "hosts" / project / environment / "credential-compose" / (consumer_id + ".json")
    return RuntimeRecipientPlan(consumer_id, raw["service"], raw["image"], slots,
        dependencies[raw["service"]], ready, compose_project, destination,
        hashlib.sha256(compiled).hexdigest(), compiled, uid, engine_socket)


__all__ = ["RuntimeRecipientPlan", "compile_runtime_plan"]
