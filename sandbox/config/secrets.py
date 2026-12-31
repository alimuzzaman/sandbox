"""Normalize registered secret sources and fixed child-use profiles."""

from __future__ import annotations

from collections.abc import Mapping
import copy
from pathlib import Path, PurePosixPath
import re

from sandbox.secrets.formats import SUPPORTED_FORMATS
from sandbox.secrets.provider_identity import canonical_https_origin
from sandbox.hosting.names import TARGET_PART_RE


_SAFE_SLUG = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
_MCP_MODE_ORDER = ("source_info", "keys", "metadata", "validate", "masked", "use")
_MCP_MODES = frozenset(_MCP_MODE_ORDER)
_SECRET_KEYS = frozenset(("sources", "useProfiles", "hostingProfiles", "ownership"))
_FILE_SOURCE_KEYS = frozenset(("type", "path", "format", "mcpModes", "egressKeys"))
_MAX_EGRESS_KEYS = 32
_INFISICAL_SOURCE_KEYS = frozenset((
    "type", "endpoint", "projectId", "environment", "path", "key",
    "clientId", "mcpModes", "timeoutSeconds",
))
_PROFILE_KEYS = frozenset((
    "source", "key", "argv", "destination", "timeoutSeconds",
    "maxOutputBytes", "mcp",
))
_HOSTING_USE_PROFILE_KEYS = frozenset((
    "consumer", "source", "key", "project", "environment", "destination",
))
# host/path of the only Git origin that may use the item, as ``_origin_repository`` writes it.
_HOSTING_REPOSITORY = re.compile(r"[a-z0-9][a-z0-9.-]*(?:/[a-z0-9_~][a-z0-9._~-]*)+")
_DANGEROUS_DESTINATIONS = frozenset((
    "NODE_OPTIONS", "PYTHONPATH", "PYTHONHOME", "PERL5OPT", "RUBYOPT",
    "BASH_ENV", "ENV", "SHELLOPTS", "PS4", "PROMPT_COMMAND",
    "GIT_ASKPASS", "SSH_ASKPASS",
))
_PROVIDER_MCP_MODE_ORDER = ("source_info", "keys", "metadata", "validate", "use")
_PROVIDER_MCP_MODES = frozenset(_PROVIDER_MCP_MODE_ORDER)
_PROVIDER_IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,255}$")
_PROVIDER_ENVIRONMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_SECRET_LIKE_METADATA = re.compile(
    r"(?:-----BEGIN [A-Z ]*PRIVATE KEY-----|\bBearer\s+|"
    r"\b(?:gh[pousr]_|github_pat_|sk_(?:test|live)_|xox[baprs]-))",
    re.IGNORECASE,
)
_MAX_PROVIDER_TIMEOUT_SECONDS = 60


def _mapping(value: object, label: str) -> dict:
    if not isinstance(value, Mapping):
        raise ValueError(f"{label} must be an object")
    return copy.deepcopy(dict(value))


def _unknown_keys(value: Mapping, allowed: frozenset[str], label: str) -> None:
    unknown = sorted(set(value) - allowed, key=repr)
    if unknown:
        raise ValueError(f"{label} has unknown keys: {unknown}")


def _slug(value: object, label: str) -> str:
    if not isinstance(value, str) or not _SAFE_SLUG.fullmatch(value):
        raise ValueError(f"secret {label} must be a lowercase safe slug")
    return value


def _env_name(value: object, label: str) -> str:
    if not isinstance(value, str) or not _ENV_NAME.fullmatch(value):
        raise ValueError(f"secret use profile {label} must be a portable environment name")
    return value


_FORMAT_SUFFIXES = {
    "binary": frozenset((".jks", ".keystore", ".p12", ".pfx")),
    "ini": frozenset((".cfg", ".conf", ".ini")),
    "json": frozenset((".json",)),
    "opaque": frozenset((".jwt", ".token")),
    "pem": frozenset((".cer", ".crt", ".key", ".pem")),
    "properties": frozenset((".properties",)),
    "toml": frozenset((".toml",)),
    "xml": frozenset((".config", ".xml")),
    "yaml": frozenset((".yaml", ".yml")),
}
_FORMAT_BASENAMES = {
    "ini": frozenset((".pypirc", "config", "credentials")),
    "opaque": frozenset((".vault-token",)),
    "properties": frozenset((".npmrc",)),
    "toml": frozenset(("credentials",)),
}


def _source_format(value: object) -> str:
    if not isinstance(value, str) or value not in SUPPORTED_FORMATS:
        raise ValueError("secret source format is not supported")
    return value


def _source_path(value: object, format_name: str, root: object = None) -> str:
    if (not isinstance(value, str) or not value or value.endswith("/") or "\\" in value or
            any(ord(char) < 32 or ord(char) == 127 for char in value)):
        raise ValueError("secret source path must be a safe project-relative file")
    candidate = PurePosixPath(value)
    if candidate.is_absolute() or ".." in candidate.parts:
        raise ValueError("secret source path must be a safe project-relative file")
    lowered = candidate.name.lower()
    if format_name == "dotenv":
        eligible = lowered.startswith(".env")
    else:
        eligible = (
            candidate.suffix.lower() in _FORMAT_SUFFIXES.get(format_name, ())
            or lowered in _FORMAT_BASENAMES.get(format_name, ())
        )
    if not eligible:
        raise ValueError("secret source path does not match its explicit format")
    if root is not None:
        project_root = Path(root).expanduser().resolve()
        try:
            (project_root / value).resolve().relative_to(project_root)
        except (OSError, ValueError) as exc:
            raise ValueError("secret source path must stay within the project root") from exc
    return value


def _mcp_modes(value: object, format_name: str) -> list[str]:
    if (not isinstance(value, list) or any(not isinstance(mode, str) for mode in value)
            or len(value) != len(set(value)) or set(value) - _MCP_MODES):
        raise ValueError(
            "secret source mcpModes must be a unique list containing only "
            "source_info, keys, metadata, validate, masked, and use"
        )
    if (format_name not in {"dotenv", "opaque"}
            and set(value) - {"source_info", "keys", "metadata"}):
        raise ValueError(
            "secret source format permits only source_info, keys, and metadata over MCP"
        )
    selected = set(value)
    return [mode for mode in _MCP_MODE_ORDER if mode in selected]


def _provider_metadata(value: object, label: str, pattern: re.Pattern[str]) -> str:
    if (not isinstance(value, str) or not value or len(value) > 256
            or any(ord(char) < 32 or ord(char) == 127 for char in value)
            or not pattern.fullmatch(value)
            or _SECRET_LIKE_METADATA.search(value)):
        raise ValueError(f"Infisical {label} must be a bounded non-secret identifier")
    return value


def _provider_endpoint(value: object) -> str:
    try:
        return canonical_https_origin(value)
    except ValueError:
        raise ValueError("Infisical endpoint must be a canonical HTTPS origin") from None


def _provider_path(value: object) -> str:
    if (not isinstance(value, str) or not value.startswith("/") or len(value) > 512
            or "\\" in value
            or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        raise ValueError("Infisical path must be a canonical absolute provider path")
    candidate = PurePosixPath(value)
    if (str(candidate) != value or value != "/" and value.endswith("/")
            or any(part in {"", ".", ".."} for part in candidate.parts[1:])):
        raise ValueError("Infisical path must be a canonical absolute provider path")
    return value


def _provider_modes(value: object) -> list[str]:
    if (not isinstance(value, list) or any(not isinstance(mode, str) for mode in value)
            or len(value) != len(set(value)) or set(value) - _PROVIDER_MCP_MODES):
        raise ValueError(
            "Infisical mcpModes must be a unique list containing only "
            "source_info, keys, metadata, validate, and use"
        )
    selected = set(value)
    return [mode for mode in _PROVIDER_MCP_MODE_ORDER if mode in selected]


def _normalize_infisical_source(name: str, descriptor: Mapping) -> dict:
    _unknown_keys(descriptor, _INFISICAL_SOURCE_KEYS, f"secret source {name!r}")
    required = ("endpoint", "projectId", "environment", "path", "key", "clientId")
    missing = [key for key in required if key not in descriptor]
    if missing:
        raise ValueError(
            f"secret source {name!r} requires {', '.join(missing)}"
        )
    key = _provider_metadata(descriptor["key"], "key", _ENV_NAME)
    path = _provider_path(descriptor["path"])
    return {
        "type": "infisical",
        "endpoint": _provider_endpoint(descriptor["endpoint"]),
        "projectId": _provider_metadata(
            descriptor["projectId"], "projectId", _PROVIDER_IDENTIFIER,
        ),
        "environment": _provider_metadata(
            descriptor["environment"], "environment", _PROVIDER_ENVIRONMENT,
        ),
        "path": path,
        "key": key,
        "clientId": _provider_metadata(
            descriptor["clientId"], "clientId", _PROVIDER_IDENTIFIER,
        ),
        "mcpModes": _provider_modes(descriptor.get("mcpModes", [])),
        "timeoutSeconds": _bounded_int(
            descriptor.get("timeoutSeconds", 10), 1,
            _MAX_PROVIDER_TIMEOUT_SECONDS, "provider timeoutSeconds",
        ),
    }


def _normalize_source(alias: object, value: object, root: object) -> tuple[str, dict]:
    name = _slug(alias, "source alias")
    if name == "personal":
        raise ValueError("secret source alias personal is reserved")
    descriptor = _mapping(value, f"secret source {name!r}")
    source_type = descriptor.get("type", "file")
    if source_type == "infisical":
        return name, _normalize_infisical_source(name, descriptor)
    if source_type != "file":
        raise ValueError(f"secret source {name!r} has an unsupported type")
    _unknown_keys(descriptor, _FILE_SOURCE_KEYS, f"secret source {name!r}")
    if "path" not in descriptor:
        raise ValueError(f"secret source {name!r} requires path")
    format_name = _source_format(descriptor.get("format", "dotenv"))
    normalized = {
        "path": _source_path(descriptor["path"], format_name, root),
        "mcpModes": _mcp_modes(descriptor["mcpModes"], format_name)
        if "mcpModes" in descriptor else [],
    }
    if "format" in descriptor:
        normalized["format"] = format_name
    if "egressKeys" in descriptor:
        normalized["egressKeys"] = _egress_keys(descriptor["egressKeys"], format_name, name)
    return name, normalized


def _egress_keys(value: object, format_name: str, name: str) -> list[str]:
    """Exact key names the owner allows to leave this host (``copy --from-remote``)."""
    if format_name != "dotenv":
        raise ValueError(f"secret source {name!r} egressKeys requires a dotenv source")
    if (not isinstance(value, list) or not 1 <= len(value) <= _MAX_EGRESS_KEYS
            or any(not isinstance(key, str) or not _ENV_NAME.fullmatch(key) for key in value)
            or len(value) != len(set(value))):
        raise ValueError(
            f"secret source {name!r} egressKeys must be a unique list of 1-{_MAX_EGRESS_KEYS} "
            "exact key names"
        )
    return sorted(value)


def _bounded_int(value: object, minimum: int, maximum: int, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
        raise ValueError(f"secret use profile {label} must be between {minimum} and {maximum}")
    return value


def _fixed_argv(value: object) -> list[str]:
    if (not isinstance(value, list) or not value or
            any(not isinstance(item, str) or not item or
                any(ord(char) < 32 or ord(char) == 127 for char in item)
                for item in value)):
        raise ValueError("secret use profile argv must be a non-empty direct argv list")
    return list(value)


def _destination(value: object) -> str:
    destination = _env_name(value, "destination")
    canonical = destination.upper()
    if (canonical.startswith("LD_") or canonical.startswith("DYLD_") or
            canonical in _DANGEROUS_DESTINATIONS):
        raise ValueError("secret use profile destination is dangerous")
    return destination


def _normalize_profile(name: object, value: object, sources: Mapping[str, dict]) -> tuple[str, dict]:
    profile_name = _slug(name, "profile name")
    descriptor = _mapping(value, f"secret use profile {profile_name!r}")
    if "consumer" in descriptor:
        source = descriptor.get("source")
        if (descriptor.keys() - {"repository"} != _HOSTING_USE_PROFILE_KEYS
                or descriptor["consumer"] != "hosting"
                or not isinstance(source, str)
                or sources.get(source, {}).get("type") != "infisical"
                or descriptor["key"] != sources[source]["key"]):
            raise ValueError("hosting use profile requires its exact registered Infisical item")
        for field in ("project", "environment"):
            part = descriptor[field]
            if not isinstance(part, str) or not TARGET_PART_RE.fullmatch(part):
                raise ValueError("hosting use profile requires an exact project and environment")
        destination = _destination(descriptor["destination"])
        if (destination.upper().startswith(("COMPOSE_", "DOCKER_", "SANDBOX_"))
                or destination.upper() in {"PATH", "HOME"}):
            raise ValueError("hosting use profile destination is reserved")
        if "repository" in descriptor:
            repository = descriptor["repository"]
            if (not isinstance(repository, str) or not _HOSTING_REPOSITORY.fullmatch(repository)
                    or repository.endswith(".git")):
                raise ValueError("hosting use profile repository must be host/path in lower case, without .git")
        return profile_name, {**descriptor, "destination": destination}
    _unknown_keys(descriptor, _PROFILE_KEYS, f"secret use profile {profile_name!r}")
    required = ("source", "key", "argv", "destination")
    missing = [key for key in required if key not in descriptor]
    if missing:
        raise ValueError(
            f"secret use profile {profile_name!r} requires {', '.join(missing)}"
        )
    source = descriptor["source"]
    if not isinstance(source, str) or (source != "personal" and source not in sources):
        raise ValueError(f"secret use profile {profile_name!r} references an unknown source")
    source_descriptor = {} if source == "personal" else sources[source]
    source_type = source_descriptor.get("type", "file")
    source_format = source_descriptor.get("format", "dotenv")
    if source_type == "infisical":
        if descriptor["key"] != source_descriptor["key"]:
            raise ValueError(
                f"secret use profile {profile_name!r} key must match its Infisical source exactly"
            )
        key = source_descriptor["key"]
    elif source_format == "dotenv":
        key = _env_name(descriptor["key"], "key")
    else:
        from sandbox.secrets.formats import SecretFormatError, validate_selector
        try:
            key = validate_selector(descriptor["key"])
        except (SecretFormatError, TypeError):
            raise ValueError("secret use profile key must be a valid source selector") from None
    enabled_for_mcp = descriptor.get("mcp", False)
    if not isinstance(enabled_for_mcp, bool):
        raise ValueError("secret use profile mcp must be a boolean")
    source_modes = [] if source == "personal" else sources[source]["mcpModes"]
    if enabled_for_mcp and "use" not in source_modes:
        raise ValueError(
            f"secret use profile {profile_name!r} requires use in source mcpModes"
        )
    return profile_name, {
        "source": source,
        "key": key,
        "argv": _fixed_argv(descriptor["argv"]),
        "destination": _destination(descriptor["destination"]),
        "timeoutSeconds": _bounded_int(
            descriptor.get("timeoutSeconds", 300), 1, 1800, "timeoutSeconds",
        ),
        "maxOutputBytes": _bounded_int(
            descriptor.get("maxOutputBytes", 1_048_576),
            1, 1_048_576, "maxOutputBytes",
        ),
        "mcp": enabled_for_mcp,
    }


def raw_secret_layer(document: Mapping | None) -> dict:
    """Extract an un-defaulted common secrets layer from one descriptor."""
    if not isinstance(document, Mapping):
        raise ValueError("project configuration must be an object")
    if "secrets" not in document:
        return {}
    return _mapping(document["secrets"], "secrets configuration")


def merge_secret_layers(target: dict, incoming: Mapping) -> None:
    """Merge disjoint machine-local layers without permitting silent replacement."""
    layer = _mapping(incoming, "machine override secrets configuration")
    _unknown_keys(layer, _SECRET_KEYS, "machine override secrets configuration")
    for category, values in layer.items():
        incoming_values = _mapping(values, f"machine secret {category}")
        existing = target.setdefault(category, {})
        if not isinstance(existing, dict):  # defensive for callers outside schema providers
            raise ValueError(f"machine secret {category} must be an object")
        duplicates = sorted(set(existing) & set(incoming_values), key=repr)
        if duplicates:
            raise ValueError(f"duplicate secret {category} across machine layers: {duplicates}")
        existing.update(incoming_values)


def owner_secret_descriptor(home: object) -> dict:
    """The secrets block that the config in this exact folder declares.

    Unlike a project, the Sandbox home is not searched for: no parent folder, no
    shared config home and no allowed-roots rule takes part.
    """
    from .descriptors import _first_config, _load_mapping, config_layer

    path = _first_config(home)
    if path is None:
        raise ValueError("the Sandbox home has no config")
    machine: dict = {}
    override = config_layer(home, tuple(
        f"sandbox.config.override{suffix}" for suffix in (".json", ".yml", ".yaml")), home=home)
    if override is not None:
        merge_secret_layers(machine, raw_secret_layer(_load_mapping(override)))
    return {"secrets": normalize_secret_config({
        "root": str(home),
        "_secrets_raw": {"project": raw_secret_layer(_load_mapping(path)), "machine_override": machine},
    })}


def normalize_secret_config(result: Mapping | None) -> dict:
    """Return strict common secret configuration from project and machine layers."""
    resolved = dict(result or {})
    raw = resolved.get("_secrets_raw")
    if raw is None:
        raw = {
            "project": resolved.get("secrets", {}),
            "machine_override": {},
        }
    raw = _mapping(raw, "secret configuration provenance")
    _unknown_keys(
        raw, frozenset(("project", "machine_override")),
        "secret configuration provenance",
    )
    project = _mapping(raw.get("project", {}), "project secrets configuration")
    machine = _mapping(
        raw.get("machine_override", {}), "machine override secrets configuration",
    )
    _unknown_keys(project, _SECRET_KEYS, "project secrets configuration")
    _unknown_keys(machine, _SECRET_KEYS, "machine override secrets configuration")

    project_sources = _mapping(project.get("sources", {}), "project secret sources")
    machine_sources = _mapping(machine.get("sources", {}), "machine secret sources")
    duplicate_sources = sorted(set(project_sources) & set(machine_sources), key=repr)
    if duplicate_sources:
        raise ValueError(f"duplicate secret source aliases across layers: {duplicate_sources}")

    root = resolved.get("root")
    sources = {}
    for alias, descriptor in (*project_sources.items(), *machine_sources.items()):
        normalized_alias, normalized = _normalize_source(alias, descriptor, root)
        sources[normalized_alias] = normalized

    project_profiles = _mapping(
        project.get("useProfiles", {}), "project secret useProfiles",
    )
    machine_profiles = _mapping(
        machine.get("useProfiles", {}), "machine secret useProfiles",
    )
    duplicate_profiles = sorted(set(project_profiles) & set(machine_profiles), key=repr)
    if duplicate_profiles:
        raise ValueError(f"duplicate secret use profile names across layers: {duplicate_profiles}")

    profiles = {}
    for name, descriptor in (*project_profiles.items(), *machine_profiles.items()):
        normalized_name, normalized = _normalize_profile(name, descriptor, sources)
        profiles[normalized_name] = normalized
    secret_config = {"sources": sources, "useProfiles": profiles}
    if "hostingProfiles" in project or "hostingProfiles" in machine:
        # Registered through this existing secrets schema provider. No argv,
        # URL, role, destination environment or execution authority is accepted.
        from sandbox.hosting.shared_credentials.profiles import normalize_hosting_profiles
        project_hosting = _mapping(project.get("hostingProfiles", {}), "hosting profiles")
        machine_hosting = _mapping(machine.get("hostingProfiles", {}), "hosting profiles")
        if set(project_hosting) & set(machine_hosting):
            raise ValueError("duplicate hosting profile names across layers")
        secret_config["hostingProfiles"] = normalize_hosting_profiles(
            {**project_hosting, **machine_hosting}, sources,
        )
    if "ownership" in project or "ownership" in machine:
        # Lazy: configurations without an ownership block keep their exact
        # previous import graph and return shape.
        from sandbox.secrets.ownership.config import normalize_ownership
        for layer in (project, machine):
            if "ownership" in layer and not isinstance(layer["ownership"], Mapping):
                raise ValueError("secret ownership configuration must be an object")
        secret_config["ownership"] = normalize_ownership(
            project.get("ownership"), machine.get("ownership"), sources, root,
        )
    return secret_config
