"""Project-local hosted Compose configuration and safe rendering helpers."""
from __future__ import annotations

import json
import hashlib
import hmac
import ipaddress
import os
import re
import shlex
import subprocess
import tempfile
import time
import urllib.parse
from pathlib import Path

from sandbox.core._config import ensure_pyyaml
from sandbox.core._paths import RUNTIME_DIR
from sandbox.hosting.state_partition import layout
from sandbox.hosting.names import TARGET_PART_RE


class HostingError(ValueError):
    pass


def _lost_worktree(worktree: Path) -> str:
    """Why a rendered stack source is no Git checkout, and what brings it back."""
    text = f"the stack's rendered source {worktree} is not a readable Git checkout"
    again = "run sb host stack up for the stack again"
    if not worktree.is_dir():
        return f"{text}: the directory is gone; {again}"
    try:
        with (worktree / ".git").open(encoding="utf-8") as handle:
            link = handle.read(4096).strip()
    except (OSError, UnicodeError):
        return f"{text}; {again}"
    recorded = Path(link.removeprefix("gitdir:").strip())
    if link.startswith("gitdir:") and recorded.is_absolute() and not recorded.exists():
        # <repository>/.git/worktrees/<name>, or a bare repository's worktrees/<name>.
        repository = recorded.parent.parent
        repository = repository.parent if repository.name == ".git" else repository
        return (f"{text}: its repository {repository} was moved or deleted; if it was moved, run "
                f"git -C NEW_REPOSITORY_PATH worktree repair {shlex.quote(str(worktree))}, otherwise {again}")
    return f"{text}; {again}"


class HostingRefusal(HostingError):
    """A hosting refusal with a stable machine-readable ``code``."""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.detail = message


# One explicit capability registry names every target mutation that must share
# the RecoveryRepository owner/CAS boundary.  Consumers validate membership
# before opening state or entering an effect.  Unknown/bypass names fail closed.
TARGET_MUTATION_CAPABILITIES = {
    "shared_credentials": "hosting.shared-credentials.v1",
    "apply": "hosting.apply.v1",
    "sync": "hosting.sync.v1",
    "login-url": "hosting.login-url.v1",
    "edge-continue": "hosting.edge-continue.v1",
    "failed-apply-recover": "hosting.failed-apply-recover.v1",
    "image-stage": "hosting.image-stage.v1",
    "image-provision": "hosting.image-provision.v2",
    "activate": "hosting.image-activate.v1",
    "adopt": "hosting.image-adopt.v1",
    "rollback": "hosting.image-rollback.v1",
    "image-recover": "hosting.image-recover.v1",
    "image-settle": "hosting.image-settle.v1",
    "destroy": "hosting.destroy.v1",
}


def target_mutation_capability(name: object) -> str:
    if type(name) is not str or name not in TARGET_MUTATION_CAPABILITIES:
        raise HostingError("unknown target mutation capability")
    return TARGET_MUTATION_CAPABILITIES[name]


_SERVICE_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*$")
_ENV_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*$")
_BASIC_AUTH_BYPASS_METHODS = frozenset({"DELETE", "GET", "HEAD", "OPTIONS", "PATCH", "POST", "PUT"})
_BASIC_AUTH_ROUTE_SEGMENT_RE = re.compile(r"[A-Za-z0-9._~-]+$")
_BASIC_AUTH_ROUTE_PARAMETER_RE = re.compile(r"\{[A-Za-z][A-Za-z0-9_]*\}$")
_STATE_FILE = RUNTIME_DIR / "hosts.json"
# Served verbatim to crawlers on a route that must never be indexed. `handle`
# (not a bare matcher + respond) so the block is mutually exclusive with the
# proxy handler and no Caddy directive-ordering subtlety can let /robots.txt
# fall through to the origin.
#
# The body is a Caddyfile quoted string spanning real newlines: `respond` emits
# a `\n` escape literally, so the two-line policy has to BE two lines.
ROBOTS_DENY_BODY = "User-agent: *\nDisallow: /\n"
_ROBOTS_DENY_BLOCK = (
    "    handle /robots.txt {\n"
    "        header Content-Type \"text/plain; charset=utf-8\"\n"
    f"        respond \"{ROBOTS_DENY_BODY}\" 200\n"
    "    }\n"
)
# Spec 081: every hosted response says "do not index". `defer` applies it after
# the handler, so it replaces any value the application sent.
_NOINDEX_HEADER_BLOCK = (
    "    header {\n"
    "        defer\n"
    "        X-Robots-Tag \"noindex, nofollow, noarchive\"\n"
    "    }\n"
)
# Spec 081 rollout: a per-apply tag the front door adds to every answer of a target
# with a gate, so delivery verification can prove an answer came from the route it
# just installed (an application, or a stale route, cannot know it).
ROUTE_TAG_HEADER = "X-Sandbox-Route"
_ROUTE_TAG_RE = re.compile(r"[0-9a-f]{32}")


def route_tag_lines(validated: dict) -> str | None:
    """The validated route tag of a render, or None. Refuses anything but 32 hex."""
    tag = validated.get("route_tag")
    if tag is None:
        return None
    if not isinstance(tag, str) or not _ROUTE_TAG_RE.fullmatch(tag):
        raise HostingError("route_tag must be 32 lowercase hex characters")
    return tag


# Spec 081 rollout: the last line of a front-door route rendered for a `share.private`
# manifest. It carries the SHA-256 of everything above it, so a failed apply can tell a
# route Sandbox rendered private (safe to put back) from anything else (removed).
_PRIVATE_ROUTE_MARK = "# sandbox-private-route v1 "


def mark_private_route(text: str) -> str:
    body = text if text.endswith("\n") else text + "\n"
    return body + _PRIVATE_ROUTE_MARK + hashlib.sha256(body.encode()).hexdigest() + "\n"


def is_marked_private_route(text) -> bool:
    """True only for an unmodified route that `mark_private_route` produced."""
    if not isinstance(text, str):
        return False
    prefix, _, last = text.rstrip("\n").rpartition("\n")
    if not last.startswith(_PRIVATE_ROUTE_MARK) or not prefix:
        return False
    digest = last[len(_PRIVATE_ROUTE_MARK):]
    return hmac.compare_digest(digest, hashlib.sha256((prefix + "\n").encode()).hexdigest())


_PORT_START = 18000
_PORT_COUNT = 1000
# Spec 071: named stack ports (Mailpit and friends) own this slice of the web
# range. New web allocations skip it; ports already recorded are kept.
STACK_PORT_START = 18100
STACK_PORT_END = 18200
_ENVIRONMENT_DISPLAY_LIMIT = 80
_ENVIRONMENT_CHOICES_LIMIT = 16
_CLOUDFLARE_PROXY_CIDRS = (
    "173.245.48.0/20", "103.21.244.0/22", "103.22.200.0/22", "103.31.4.0/22",
    "141.101.64.0/18", "108.162.192.0/18", "190.93.240.0/20", "188.114.96.0/20",
    "197.234.240.0/22", "198.41.128.0/17", "162.158.0.0/15", "104.16.0.0/13",
    "104.24.0.0/14", "172.64.0.0/13", "131.0.72.0/22", "2400:cb00::/32",
    "2606:4700::/32", "2803:f800::/32", "2405:b500::/32", "2405:8100::/32",
    "2a06:98c0::/29", "2c0f:f248::/32",
)


def normalize_hostname(value: str, *, wildcard: bool = True) -> str:
    host = (value or "").strip().rstrip(".").lower()
    prefix = ""
    if host.startswith("*."):
        if not wildcard:
            raise HostingError("wildcard hostname is not allowed here")
        prefix, host = "*.", host[2:]
    if not host or "/" in host or ":" in host or ".." in host:
        raise HostingError(f"invalid hostname {value!r}")
    try:
        encoded = host.encode("idna").decode("ascii")
    except UnicodeError as exc:
        raise HostingError(f"invalid internationalized hostname {value!r}") from exc
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", encoded):
        raise HostingError(f"invalid hostname {value!r}")
    if len(encoded) > 253 or any(len(label) > 63 for label in encoded.split(".")):
        raise HostingError(f"invalid hostname {value!r}")
    return prefix + encoded


def _normalize_redirect_target(value: object) -> str:
    """Return a canonical HTTPS hostname target for a redirect route.

    Caddy appends ``{uri}`` to this value, so allowing a target path or query
    would duplicate or discard a request path/query instead of preserving it.
    Canonicalising the hostname here also ensures that state, DNS planning, and
    the rendered Caddyfile use the same ASCII IDN form.
    """
    if not isinstance(value, str):
        raise HostingError("redirect aliases require an https target")
    try:
        parsed = urllib.parse.urlsplit(value.strip())
        port = parsed.port
    except ValueError as exc:
        raise HostingError("redirect aliases require a valid https target") from exc
    if (parsed.scheme.lower() != "https" or not parsed.netloc or parsed.username
            or parsed.password or not parsed.hostname):
        raise HostingError("redirect aliases require an https target")
    if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
        raise HostingError("redirect aliases must target a hostname without a path, query, or fragment")
    hostname = normalize_hostname(parsed.hostname, wildcard=False)
    authority = hostname if port is None else f"{hostname}:{port}"
    return f"https://{authority}"


def _reject_redirect_cycles(routes: list[dict]) -> None:
    """Reject cycles among declared redirect aliases before any remote action."""
    redirects = {
        route["hostname"]: normalize_hostname(
            urllib.parse.urlsplit(route["target"]).hostname or "", wildcard=False
        )
        for route in routes if route["mode"] == "redirect"
    }
    for start in redirects:
        visited: set[str] = set()
        current = start
        while current in redirects:
            if current in visited:
                chain = " -> ".join([*visited, current])
                raise HostingError(f"redirect aliases form a cycle ({chain})")
            visited.add(current)
            current = redirects[current]


def _project_root(project_dir: str | Path) -> Path:
    """Return the validated manifest parent, not an arbitrary outer checkout.

    Hosting callers often receive a path from a nested workspace or a file
    picker.  Walk upward only until the nearest manifest so a nested manifest
    owns its Compose/source root; never replace it with the caller's outer Git
    checkout.  Passing the manifest file itself is supported for adapters that
    already resolved the exact path.
    """
    candidate = Path(project_dir).expanduser().resolve()
    if candidate.is_file():
        if candidate.name != "sandbox.hosting.yml":
            raise HostingError(f"expected sandbox.hosting.yml, got {candidate.name}")
        candidate = candidate.parent
    for root in (candidate, *candidate.parents):
        manifest = root / "sandbox.hosting.yml"
        if manifest.is_file():
            return root
    manifest = candidate / "sandbox.hosting.yml"
    raise HostingError(f"missing {manifest}; add a project-local sandbox.hosting.yml")


def load_manifest(project_dir: str | Path) -> tuple[Path, dict]:
    root = _project_root(project_dir)
    ensure_pyyaml()
    import yaml
    manifest_path = root / "sandbox.hosting.yml"
    try:
        data = yaml.safe_load(manifest_path.read_text()) or {}
    except yaml.YAMLError as exc:
        raise HostingError(f"invalid sandbox.hosting.yml: {exc}") from exc
    if not isinstance(data, dict):
        raise HostingError("sandbox.hosting.yml must contain a mapping")
    # Internal provenance is carried alongside the validated result so the
    # CLI/MCP result can show both paths without making callers rediscover the
    # manifest.  It is not a user-configurable field and is never serialized
    # into the project manifest.
    data = {**data, "_manifest_path": str(manifest_path), "_manifest_root": str(root)}
    return root, data


def _git_root(path: Path) -> Path | None:
    """Return the checkout boundary that may contain a nested manifest.

    A hosting manifest may intentionally point at a sibling/parent source
    directory (for example ``config/sandbox.hosting.yml`` with
    ``source_root: ../site``), but it must not be able to broaden deployment
    to an arbitrary directory outside the checkout.  Git is the authoritative
    boundary for a project checkout; when there is no checkout boundary we
    retain the safer historical restriction to the manifest directory.
    """
    environment = {
        key: value for key, value in os.environ.items()
        if not key.upper().startswith("GIT_")
    }
    result = subprocess.run(
        ["git", "-C", str(path), "rev-parse", "--show-toplevel"],
        env=environment, capture_output=True, text=True, check=False,
    )
    if result.returncode != 0:
        return None
    value = (result.stdout or "").strip()
    return Path(value).resolve() if value else None


def _environment(manifest: dict, name: str | None) -> tuple[str, dict]:
    environments = manifest.get("environments")
    if not isinstance(environments, dict) or not environments:
        raise HostingError("manifest requires a non-empty environments mapping")
    if name is None:
        if len(environments) != 1:
            raise HostingError(
                "--environment is required when a manifest has multiple environments; "
                f"available: {_environment_choices(environments)}"
            )
        name = next(iter(environments))
    env = environments.get(name)
    if not isinstance(env, dict):
        raise HostingError(
            f"unknown hosting environment {_environment_display_name(name)}; "
            f"available: {_environment_choices(environments)}"
        )
    return name, env


def _environment_display_name(value: object) -> str:
    """Return one bounded, terminal-safe representation of a manifest key."""
    text = str(value)
    if len(text) > _ENVIRONMENT_DISPLAY_LIMIT:
        text = text[:_ENVIRONMENT_DISPLAY_LIMIT - 3] + "..."
    # ``ascii`` quotes strings and escapes controls, bidi characters, and all
    # non-ASCII text.  Manifest keys are untrusted input and must never be
    # allowed to inject terminal control sequences into a CLI error.
    return ascii(text)


def _environment_choices(environments: dict) -> str:
    """Return deterministic, bounded choices for an actionable selection error."""
    choices = sorted(_environment_display_name(value) for value in environments)
    visible = choices[:_ENVIRONMENT_CHOICES_LIMIT]
    if len(choices) > _ENVIRONMENT_CHOICES_LIMIT:
        visible.append(f"... ({len(choices) - _ENVIRONMENT_CHOICES_LIMIT} more)")
    return ", ".join(visible) or "(none)"


def environment_names(project_dir: str | Path) -> tuple[str, ...]:
    """Return declared hosting environment names in deterministic order.

    This is a read-only discovery helper for callers that explicitly want to
    validate every environment.  Individual validation still goes through
    :func:`validate_manifest`, so this helper never turns discovery into a
    deploy or secret-resolution operation.
    """
    _root, manifest = load_manifest(project_dir)
    environments = manifest.get("environments")
    if not isinstance(environments, dict) or not environments:
        raise HostingError("manifest requires a non-empty environments mapping")
    names = tuple(sorted(
        (name for name in environments if isinstance(name, str)),
        key=lambda value: _environment_display_name(value),
    ))
    if len(names) != len(environments):
        raise HostingError("manifest environment names must be strings")
    return names


def _environment_values(value: object, name: str) -> dict[str, str]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise HostingError(f"secrets.{name} must be a mapping")
    result: dict[str, str] = {}
    for key, item in value.items():
        if not isinstance(key, str) or not _ENV_RE.fullmatch(key):
            raise HostingError(f"secrets.{name} contains an invalid environment key")
        if not isinstance(item, (str, int, float, bool)):
            raise HostingError(f"secrets.{name}.{key} must be a scalar")
        result[key] = str(item)
    return result


def _secrets(env: dict) -> dict:
    raw = env.get("secrets")
    if raw is None:
        return {"values": {}, "required": {}, "generated": {}}
    if not isinstance(raw, dict):
        raise HostingError("secrets must be a mapping")
    values = _environment_values(raw.get("values"), "values")
    required_raw = raw.get("required")
    profiles = {}
    if isinstance(required_raw, dict):
        required_raw = dict(required_raw)
        for destination, binding in required_raw.items():
            if not isinstance(binding, dict):
                continue
            source, profile = binding.get("source"), binding.get("provider_profile")
            if (set(binding) != {"source", "provider_profile"} or not isinstance(source, str)
                    or not _ENV_RE.fullmatch(source) or source in profiles
                    or not isinstance(profile, str) or not 1 <= len(profile) <= 63
                    or not TARGET_PART_RE.fullmatch(profile) or profile.endswith("-")):
                raise HostingRefusal("hosting_secret_profile_invalid",
                                     "required provider bindings need an exact source name and profile")
            profiles[source] = profile
            required_raw[destination] = source
    required = _environment_values(required_raw, "required")
    generated = _environment_values(raw.get("generated"), "generated")
    duplicate = (set(values) & set(required)) | (set(values) & set(generated)) | (set(required) & set(generated))
    if duplicate:
        raise HostingError(f"secret environment keys may only appear once: {', '.join(sorted(duplicate))}")
    for source in [*required.values(), *generated.values()]:
        if not _ENV_RE.fullmatch(source):
            raise HostingError("secret source names must be environment variable names")
    secrets = {"values": values, "required": required, "generated": generated}
    if profiles:
        # No count limit: each item read has its own timeout and audit entry.
        if any(list(required.values()).count(source) != 1
               or source in generated.values() for source in profiles):
            raise HostingRefusal(
                "hosting_secret_profile_invalid",
                "a provider-backed source must supply exactly one required key and no generated key",
            )
        secrets["provider_profiles"] = profiles
    scope = raw.get("provider_scope", "project")
    if scope not in ("project", "owner") or ("provider_scope" in raw and not profiles):
        raise HostingRefusal("hosting_secret_profile_invalid",
                             "secrets.provider_scope is project or owner, and needs a provider binding")
    if scope == "owner":
        secrets["provider_scope"] = scope
    return secrets


def _derived_environment(deploy: dict, secrets: dict) -> dict[str, str | dict]:
    raw = deploy.get("derived_environment")
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise HostingError("deploy.derived_environment must be a mapping")
    if not deploy.get("require_clean"):
        raise HostingError("deploy.derived_environment requires deploy.require_clean: true")
    collisions = set(raw) & {
        *secrets["values"], *secrets["required"], *secrets["generated"],
    }
    if collisions:
        raise HostingError(
            "deploy.derived_environment keys must not overlap secret environment keys: "
            + ", ".join(sorted(str(key) for key in collisions))
        )
    result: dict[str, str | dict] = {}
    for key, provider in raw.items():
        if not isinstance(key, str) or not _ENV_RE.fullmatch(key):
            raise HostingError("deploy.derived_environment contains an invalid environment key")
        if provider == "pushed_commit_sha":
            result[key] = provider
            continue
        if (not isinstance(provider, dict)
                or set(provider) != {"provider", "inputs"}
                or provider.get("provider") != "hmac_sha256_v1"):
            raise HostingError("deploy.derived_environment providers must be pushed_commit_sha or hmac_sha256_v1")
        inputs = provider["inputs"]
        declared = set(secrets["values"]) | set(secrets["required"]) | set(secrets["generated"])
        if (not isinstance(inputs, dict) or not 1 <= len(inputs) <= 64
                or any(not isinstance(name, str) or not _ENV_RE.fullmatch(name)
                       or name not in declared or mode not in ("value", "presence")
                       for name, mode in inputs.items())):
            raise HostingError("hmac_sha256_v1 inputs must name declared environment keys with value or presence mode")
        if any(mode == "value" and secrets["required"].get(name) in secrets.get("provider_profiles", {})
               for name, mode in inputs.items()):
            raise HostingRefusal("hosting_secret_profile_invalid",
                                 "provider-backed values cannot be used as value-mode fingerprint inputs")
        result[key] = {"provider": "hmac_sha256_v1", "inputs": dict(sorted(inputs.items()))}
    return result


def _fingerprint_warnings(deploy: dict, secrets: dict) -> list[str]:
    private_names = set(secrets["required"]) | set(secrets["generated"])
    names = sorted({name
                    for provider in deploy.get("derived_environment", {}).values()
                    if isinstance(provider, dict) and provider["provider"] == "hmac_sha256_v1"
                    for name, mode in provider["inputs"].items()
                    if mode == "value" and name in private_names})
    if not names:
        return []
    return ["value-mode fingerprint over required/generated secrets " + ", ".join(names)
            + ": hash is guessable if the secret is low-entropy"]


def _autologin(env: dict) -> dict | None:
    """Validate an opt-in one-time WordPress login-link integration."""
    raw = env.get("autologin")
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise HostingError("autologin must be a mapping")
    from sandbox.hosting import login_service
    raw = login_service.wordpress_declaration(raw)
    if raw is None:
        return None
    user = str(raw.get("user") or "").strip()
    if not user or len(user) > 60 or any(ord(char) < 33 or ord(char) > 126 for char in user):
        raise HostingError("autologin.user must be a printable WordPress login name")
    path = str(raw.get("container_path") or "").strip()
    candidate = Path(path)
    if not path.startswith("/") or ".." in candidate.parts or candidate.suffix != ".php":
        raise HostingError("autologin.container_path must be an absolute PHP file path")
    ttl = raw.get("ttl_seconds", 900)
    if not isinstance(ttl, int) or not 60 <= ttl <= 3600:
        raise HostingError("autologin.ttl_seconds must be an integer from 60 to 3600")
    service = str(raw.get("service") or "").strip()
    if service and not _SERVICE_RE.fullmatch(service):
        raise HostingError("autologin.service contains unsupported characters")
    request_path = str(raw.get("request_path") or "/").strip()
    if (not re.fullmatch(r"/[A-Za-z0-9._~/-]*", request_path)
            or ".." in Path(request_path).parts):
        raise HostingError("autologin.request_path must be a clean absolute URL path")
    return {"user": user, "container_path": path, "ttl_seconds": ttl,
            "service": service or None, "request_path": request_path}


def _basic_auth(env: dict) -> dict | None:
    """Validate an optional origin Basic Auth gate.

    The password is deliberately represented only by a secret-store reference;
    the manifest must never contain the credential itself or a generated hash.
    """
    raw = env.get("basic_auth")
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise HostingError("basic_auth must be a mapping")
    username = str(raw.get("username") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", username):
        raise HostingError("basic_auth.username must be 1-64 alphanumeric, dot, underscore, or hyphen characters")
    password_secret = str(raw.get("password_secret") or "").strip()
    if not _ENV_RE.fullmatch(password_secret):
        raise HostingError("basic_auth.password_secret must be an environment variable name")
    result = {"username": username, "password_secret": password_secret}
    bypass_ips = raw.get("bypass_ips", [])
    if not isinstance(bypass_ips, list):
        raise HostingError("basic_auth.bypass_ips must be a list")
    normalized_ips: list[str] = []
    for bypass_ip in bypass_ips:
        try:
            parsed_bypass_ip = ipaddress.ip_address(str(bypass_ip).strip())
        except ValueError as exc:
            raise HostingError("basic_auth.bypass_ips must contain valid IP addresses") from exc
        if not parsed_bypass_ip.is_global:
            raise HostingError("basic_auth.bypass_ips must contain public IP addresses")
        candidate_ip = str(parsed_bypass_ip)
        if candidate_ip in normalized_ips:
            raise HostingError("basic_auth.bypass_ips must not contain duplicates")
        normalized_ips.append(candidate_ip)
    if normalized_ips:
        result["bypass_ips"] = normalized_ips
    bypass_paths = raw.get("bypass_paths", [])
    if not isinstance(bypass_paths, list):
        raise HostingError("basic_auth.bypass_paths must be a list")
    normalized_paths: list[str] = []
    for path in bypass_paths:
        candidate = str(path).strip()
        if (
            not candidate.startswith("/")
            or candidate == "/"
            or ".." in candidate
            or any(character in candidate for character in "\r\n*?{}")
        ):
            raise HostingError("basic_auth.bypass_paths must contain exact non-root URL paths")
        if candidate in normalized_paths:
            raise HostingError("basic_auth.bypass_paths must not contain duplicates")
        normalized_paths.append(candidate)
    if normalized_paths:
        result["bypass_paths"] = normalized_paths
    bypass_routes = raw.get("bypass_routes", [])
    if not isinstance(bypass_routes, list) or len(bypass_routes) > 64:
        raise HostingError("basic_auth.bypass_routes must be a list of at most 64 routes")
    normalized_routes: list[dict] = []
    seen_routes: set[tuple[str, str]] = set()
    for route in bypass_routes:
        if not isinstance(route, dict) or not route or set(route) - {"path", "path_template", "methods"}:
            raise HostingError("basic_auth.bypass_routes entries must contain only path or path_template plus methods")
        has_path = "path" in route
        has_template = "path_template" in route
        if has_path == has_template:
            raise HostingError("basic_auth.bypass_routes entries require exactly one of path or path_template")
        methods = route.get("methods")
        if not isinstance(methods, list) or not methods:
            raise HostingError("basic_auth.bypass_routes methods must be a non-empty list")
        normalized_methods: list[str] = []
        for method in methods:
            candidate_method = str(method).strip().upper()
            if candidate_method not in _BASIC_AUTH_BYPASS_METHODS:
                raise HostingError("basic_auth.bypass_routes methods must use standard HTTP methods")
            if candidate_method in normalized_methods:
                raise HostingError("basic_auth.bypass_routes methods must not contain duplicates")
            normalized_methods.append(candidate_method)
        field = "path" if has_path else "path_template"
        candidate_path = str(route[field]).strip()
        segments = candidate_path.removeprefix("/").split("/")
        if (
            not candidate_path.startswith("/")
            or candidate_path == "/"
            or not segments
            or any(not segment for segment in segments)
        ):
            raise HostingError("basic_auth.bypass_routes paths must be non-root absolute URL paths")
        has_parameter = False
        for segment in segments:
            if _BASIC_AUTH_ROUTE_PARAMETER_RE.fullmatch(segment):
                has_parameter = True
            elif segment in {".", ".."} or not _BASIC_AUTH_ROUTE_SEGMENT_RE.fullmatch(segment):
                raise HostingError("basic_auth.bypass_routes paths contain an unsafe segment")
        if has_template != has_parameter:
            raise HostingError("basic_auth.bypass_routes path_template must contain at least one {parameter}")
        route_key = (field, candidate_path)
        if route_key in seen_routes:
            raise HostingError("basic_auth.bypass_routes must not contain duplicates")
        seen_routes.add(route_key)
        normalized_routes.append({field: candidate_path, "methods": normalized_methods})
    if normalized_routes:
        result["bypass_routes"] = normalized_routes
    return result


def _external_dns(cf: dict, routes: list[dict], *, proxied: bool) -> list[str] | None:
    """``cloudflare.external_dns``: declared hostnames whose DNS Sandbox never manages.

    Absent stays absent (``None``) so existing manifests keep their digests. Each
    entry must be an exact declared route hostname, listed once. Proxied hosting
    is refused: its Origin CA certificate and strict SSL rely on the proxied
    record Sandbox writes.
    """
    if "external_dns" not in cf:
        return None
    value = cf.get("external_dns")
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise HostingError("cloudflare.external_dns must be a list of declared hostnames")
    declared = {route["hostname"] for route in routes}
    names: list[str] = []
    for item in value:
        try:
            hostname = normalize_hostname(item, wildcard=False)
        except HostingError:
            raise HostingError(
                f"cloudflare.external_dns entry {item!r} must be one exact hostname "
                "(no wildcard)") from None
        if hostname not in declared:
            raise HostingError(
                f"cloudflare.external_dns lists {hostname}, which is not a declared host "
                "route (host.primary or host.aliases)")
        if hostname in names:
            raise HostingError(f"cloudflare.external_dns lists {hostname} twice")
        names.append(hostname)
    if names and proxied:
        raise HostingError(
            "cloudflare.external_dns requires DNS-only hosting (proxied: false); proxied "
            "hosting needs the proxied record Sandbox manages")
    return sorted(names)


def _validate_wildcard_dns(routes: list[dict], *, public_acme: bool) -> None:
    """``cloudflare.dns: wildcard``: every name is ``<label>.<zone>`` of one zone, DNS-only ACME.

    ``external_dns`` names may be listed: another system owns their records (for
    example a Cloudflare-for-SaaS custom hostname), so the wildcard never has to
    answer for them. They still sit under the zone and are served by the route.
    """
    if not public_acme:
        raise HostingError("cloudflare.dns: wildcard requires DNS-only ACME "
                           "(proxied: false, tls: acme)")
    zones = set()
    for route in routes:
        label, _, zone = route["hostname"].partition(".")
        if not label or "*" in label or zone.count(".") < 1:
            raise HostingError(
                f"cloudflare.dns: wildcard covers <label>.<zone> names only; "
                f"{route['hostname']} is not one")
        zones.add(zone)
    if len(zones) != 1:
        raise HostingError("cloudflare.dns: wildcard needs every host name under one zone; "
                           "found " + ", ".join(sorted(zones)))


def dns_mode(validated: dict) -> str:
    """``cloudflare.dns`` as declared: ``auto`` (default), ``exact`` or ``wildcard``."""
    return str((validated.get("cloudflare") or {}).get("dns") or "auto")


def wildcard_zone(validated: dict) -> str | None:
    """The zone a ``cloudflare.dns: wildcard`` target is served under, else None."""
    if dns_mode(validated) != "wildcard":
        return None
    return validated["routes"][0]["hostname"].partition(".")[2]


def external_dns_hostnames(validated: dict) -> list[str]:
    """Route hostnames whose DNS records are managed outside Sandbox."""
    return list((validated.get("cloudflare") or {}).get("external_dns") or [])


def _basic_auth_route_pattern(path_template: str) -> str:
    segments = path_template.removeprefix("/").split("/")
    rendered = [
        "[^/]+" if _BASIC_AUTH_ROUTE_PARAMETER_RE.fullmatch(segment) else re.escape(segment)
        for segment in segments
    ]
    return "^/" + "/".join(rendered) + "$"


_DECLARED_PORT_NAME_RE = re.compile(r"[a-z][a-z0-9-]{0,31}\Z")
_DECLARED_PORTS_LIMIT = 32


def validate_declared_ports(value: object, *, stack: bool) -> dict[str, int]:
    """Named loopback ports a plain target's own Compose publishes (``ports: {mailpit: 8026}``).

    Sandbox allocates nothing for them; the panel only shows them, and a Mailpit
    port still needs a managed tailnet name for that exact upstream before it
    links an inbox. A port in a range Sandbox allocates (target, stack and
    side-loaded revision and login-gate ports) is refused. A pinned stack port
    or an instance's Mailpit port can still match; the panel's claim count
    catches those. The panel reads summaries through this same check.
    """
    from sandbox.hosting.blue_green import SIDE_OFFSET
    from sandbox.hosting.login_service import GATE_PORT_OFFSET
    managed = tuple((_PORT_START + offset, _PORT_START + offset + _PORT_COUNT)
                    for offset in (0, SIDE_OFFSET, GATE_PORT_OFFSET))
    if value is None:
        return {}
    if stack:
        raise HostingError("ports is for a plain hosted target; a stack names its ports in stack.ports")
    if not isinstance(value, dict) or not value or len(value) > _DECLARED_PORTS_LIMIT:
        raise HostingError(f"ports must map 1 to {_DECLARED_PORTS_LIMIT} names to loopback ports")
    ports: dict[str, int] = {}
    for name, port in value.items():
        if not isinstance(name, str) or not _DECLARED_PORT_NAME_RE.fullmatch(name):
            raise HostingError("ports names must start with a lowercase letter and use lowercase "
                               "letters, digits and hyphens (at most 32 characters)")
        if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
            raise HostingError(f"ports.{name} must be an integer between 1 and 65535")
        for start, end in managed:
            if start <= port < end:
                raise HostingError(f"ports.{name} is in Sandbox's managed range {start}-{end - 1}; "
                                   "declare the fixed loopback port your own Compose publishes")
        ports[name] = port
    if len(set(ports.values())) != len(ports):
        raise HostingError("ports must not give two names the same port")
    return dict(sorted(ports.items()))


def require_site_baseline_runtime(validated: dict) -> None:
    """Keep partial baseline source inert until the complete runtime is installed.

    Parsing a declaration or obtaining an owner-context frame is not proof of
    the gate, driver, admission and writer integrations required for apply.
    There is deliberately no config/environment override for this refusal.
    """
    if "site_baseline" in validated:
        raise HostingRefusal(
            "site_baseline_unsupported",
            "hosted site baseline execution is not available in this revision")


def validate_manifest(project_dir: str | Path, environment: str | None = None, *,
                      git_root_observer=None) -> dict:
    root, manifest = load_manifest(project_dir)
    return validate_loaded(root, manifest, environment, git_root_observer=git_root_observer)


def require_host_guard_check(guard_check, *, creating: bool = False) -> None:
    """A site baseline may only declare this host's readiness command.

    Every manifest validation compares the declared command with the host's
    ``hosting.site_baseline.guard_check`` when that key is set. When it is
    unset, only target creation (``creating=True``) refuses; re-validating an
    existing manifest (share, exec, login, follow) on a machine without the key
    skips the comparison. Stored targets keep the command they were created with.
    """
    from sandbox.config.host_guards import HostGuardConfigError, host_guard_check
    try:
        allowed = host_guard_check()
    except HostGuardConfigError as exc:
        raise HostingRefusal("site_baseline_invalid", str(exc)) from None
    if allowed is None:
        if not creating:
            return
        raise HostingRefusal("site_baseline_invalid",
                             "this host sets no hosting.site_baseline.guard_check in sandbox.local.yml")
    if tuple(guard_check) != allowed:
        raise HostingRefusal("site_baseline_invalid",
                             "guard_check does not match this host's hosting.site_baseline.guard_check")

def validate_loaded(root: Path, manifest: dict, environment: str | None = None, *,
                    require_checkout: bool = True, git_root_observer=None) -> dict:
    """Validate an already-loaded manifest.

    ``require_checkout=False`` lets ``sb host stack up --plan`` validate a
    rendered stack manifest against a throwaway export of its compose files
    without creating a Git worktree.
    """
    from sandbox.hosting import stack_template
    observe_git_root = _git_root if git_root_observer is None else git_root_observer
    kind = stack_template.manifest_kind(manifest)
    if kind == "template":
        raise stack_template.refuse_plain_use()
    stack = None
    from sandbox.core import _paths
    if kind == "rendered":
        stack = stack_template.rendered_instance(
            manifest, manifest.get("_manifest_path", str(root / "sandbox.hosting.yml")),
            _paths.RUNTIME_DIR / "stacks")
    if manifest.get("version") != 1:
        raise HostingError("manifest version must be 1")
    project = str(manifest.get("project") or "").strip()
    if not TARGET_PART_RE.fullmatch(project):
        raise HostingError("project must use lowercase letters, numbers, and hyphens")
    env_name, env = _environment(manifest, environment)
    # A manifest may explicitly name a source root relative to its own parent
    # (for example ``source_root: ../site``).  The default is the manifest
    # parent; importantly, the caller's outer checkout is never substituted.
    # Resolve and constrain the declaration before interpreting any Compose
    # paths.  An ancestor source root is allowed only when it remains inside
    # the Git checkout that owns the manifest, so the declaration is exact
    # without becoming an arbitrary path traversal primitive.
    declared_source_root = manifest.get("source_root", manifest.get("project_root", "."))
    if not isinstance(declared_source_root, str) or not declared_source_root.strip():
        raise HostingError("source_root must be a non-empty relative directory")
    if stack is not None:
        # A rendered stack manifest lives in Sandbox runtime state and points
        # at the clean worktree `sb host stack up` created for its commit.
        source_root_path = Path(stack["source_root"]).resolve()
        checkout_root = observe_git_root(source_root_path) if source_root_path.is_dir() else None
        if require_checkout:
            worktrees = (_paths.RUNTIME_DIR / "stacks" / stack["slug"] / "source").resolve()
            if worktrees not in source_root_path.parents:
                raise HostingError(
                    "a rendered stack source_root must be a worktree `sb host stack up` created")
            if checkout_root is None:
                raise HostingError(_lost_worktree(source_root_path))
    else:
        if Path(declared_source_root).is_absolute():
            raise HostingError("source_root must be a non-empty relative directory")
        source_root_path = (root / declared_source_root).resolve()
        if source_root_path != root.resolve():
            checkout_root = observe_git_root(root)
            if checkout_root is None:
                raise HostingError("source_root must stay within the manifest project root")
            try:
                source_root_path.relative_to(checkout_root)
            except ValueError as exc:
                raise HostingError("source_root must stay within the manifest checkout") from exc
        else:
            checkout_root = observe_git_root(source_root_path)
    source_root_nested = bool(checkout_root and source_root_path != checkout_root)
    if not source_root_path.is_dir():
        raise HostingError(f"source_root does not exist: {declared_source_root}")
    source_root = source_root_path
    compose = env.get("compose") or {}
    files = compose.get("files") or []
    if not isinstance(files, list) or not files or not all(isinstance(f, str) and f for f in files):
        raise HostingError("compose.files must list one or more compose files")
    compose_paths: list[str] = []
    for file_name in files:
        file_path = Path(file_name)
        if file_path.is_absolute():
            raise HostingError("compose files must be relative to the source root")
        resolved_file = (source_root / file_path).resolve()
        try:
            resolved_file.relative_to(source_root.resolve())
        except ValueError as exc:
            raise HostingError("compose files must stay within the source root") from exc
        if not resolved_file.is_file():
            raise HostingError(f"compose file does not exist: {file_name}")
        # Keep the manifest's declared relative spelling for compatibility;
        # source_root is explicit in the validated envelope and consumers join
        # these paths against that root.
        compose_paths.append(file_name)
    if not str(compose.get("service") or "").strip() or not isinstance(compose.get("container_port"), int):
        raise HostingError("compose.service and integer compose.container_port are required")
    if not _SERVICE_RE.fullmatch(str(compose["service"])):
        raise HostingError("compose.service contains unsupported characters")
    if not 1 <= compose["container_port"] <= 65535:
        raise HostingError("compose.container_port must be between 1 and 65535")
    init_services = compose.get("init_services", [])
    if not isinstance(init_services, list) or not all(isinstance(s, str) and _SERVICE_RE.fullmatch(s) for s in init_services):
        raise HostingError("compose.init_services must be a list of service names")
    background_services = compose.get("background_services", [])
    if not isinstance(background_services, list) or not all(isinstance(s, str) and _SERVICE_RE.fullmatch(s) for s in background_services):
        raise HostingError("compose.background_services must be a list of service names")
    declared_services = [str(compose["service"]), *init_services, *background_services]
    if len(declared_services) != len(set(declared_services)):
        raise HostingError("compose service names must not be duplicated across service lists")
    # A no-build environment must use only explicit images that already exist
    # on the host. Apply preflights every declared service and carries Compose's
    # hard --no-build flag; missing image evidence fails closed.
    build = compose.get("build", True)
    if not isinstance(build, bool):
        raise HostingError("compose.build must be true or false")
    build_timeout_seconds = compose.get("build_timeout_seconds", 900)
    if (isinstance(build_timeout_seconds, bool)
            or not isinstance(build_timeout_seconds, int)
            or not 60 <= build_timeout_seconds <= 7200):
        raise HostingError(
            "compose.build_timeout_seconds must be an integer between 60 and 7200"
        )
    healthcheck = env.get("healthcheck") or {}
    if not isinstance(healthcheck.get("path"), str) or not healthcheck["path"].startswith("/"):
        raise HostingError("healthcheck.path must start with /")
    if not isinstance(healthcheck.get("statuses"), list) or not healthcheck["statuses"]:
        raise HostingError("healthcheck.statuses must be a non-empty list")
    if "deadline_seconds" in healthcheck:
        deadline_seconds = healthcheck["deadline_seconds"]
        if (
            isinstance(deadline_seconds, bool)
            or not isinstance(deadline_seconds, int)
            or not 60 <= deadline_seconds <= 600
        ):
            raise HostingError(
                "healthcheck.deadline_seconds must be an integer between 60 and 600"
            )
    host = env.get("host") or {}
    primary = normalize_hostname(str(host.get("primary") or ""), wildcard=False)
    aliases = host.get("aliases") or []
    if not isinstance(aliases, list):
        raise HostingError("host.aliases must be a list")
    routes = [{"hostname": primary, "mode": "serve", "primary": True}]
    seen = {primary}
    for alias in aliases:
        if not isinstance(alias, dict):
            raise HostingError("each host alias must be a mapping")
        hostname = normalize_hostname(str(alias.get("hostname") or ""))
        mode = alias.get("mode")
        if mode not in {"serve", "redirect"}:
            raise HostingError(f"alias {hostname} must set mode to serve or redirect")
        if hostname in seen:
            raise HostingError(f"duplicate hostname {hostname}")
        if hostname.startswith("*.") and mode != "serve":
            raise HostingError("wildcard aliases may only serve an application")
        target = alias.get("target")
        if mode == "redirect":
            target = _normalize_redirect_target(target)
            if normalize_hostname(urllib.parse.urlsplit(target).hostname or "", wildcard=False) == hostname:
                raise HostingError(f"redirect alias {hostname} cannot target itself")
        routes.append({"hostname": hostname, "mode": mode, "target": target, "primary": False})
        seen.add(hostname)
    _reject_redirect_cycles(routes)
    deploy = env.get("deploy") or {}
    if not isinstance(deploy.get("allowed_branches") or [], list) or not deploy["allowed_branches"] or not isinstance(deploy.get("require_clean"), bool):
        raise HostingError("deploy.allowed_branches and deploy.require_clean are required")
    secrets = _secrets(env)
    if secrets.get("provider_profiles") and not deploy["require_clean"]:
        raise HostingRefusal("hosting_secret_profile_invalid",
                             "hosting use profiles require deploy.require_clean: true")
    min_free_disk_mb = deploy.get("min_free_disk_mb", 1024)
    if isinstance(min_free_disk_mb, bool) or not isinstance(min_free_disk_mb, int) or not 1 <= min_free_disk_mb <= 1_048_576:
        raise HostingError("deploy.min_free_disk_mb must be an integer between 1 and 1048576")
    from sandbox.hosting import blue_green
    try:
        blue_green_plan = blue_green.validate(deploy, {
            "service": str(compose["service"]), "init_services": init_services,
            "background_services": background_services})
    except ValueError as exc:
        raise HostingError(str(exc)) from None
    deploy = {
        **deploy,
        "min_free_disk_mb": min_free_disk_mb,
        "derived_environment": _derived_environment(deploy, secrets),
        "blue_green_plan": blue_green_plan,
    }
    cf = env.get("cloudflare") or {}
    proxied_origin_ca = (
        cf.get("proxied") is True
        and cf.get("tls") == "origin-ca"
        and cf.get("ssl_mode") == "strict"
    )
    public_acme = (
        cf.get("proxied") is False
        and cf.get("tls") == "acme"
        and "ssl_mode" not in cf
    )
    if not (proxied_origin_ca or public_acme):
        raise HostingError(
            "Cloudflare must use either proxied Origin CA with strict SSL "
            "or DNS-only public ACME"
        )
    cf_dns = cf.get("dns")
    if "dns" in cf:
        if not isinstance(cf_dns, str) or cf_dns not in {"auto", "exact", "wildcard"}:
            raise HostingError("cloudflare.dns must be auto, exact or wildcard")
    if public_acme and any(route["hostname"].startswith("*.") for route in routes):
        raise HostingError("public ACME does not support wildcard routes without a DNS challenge")
    external_dns = _external_dns(cf, routes, proxied=bool(cf.get("proxied")))
    if cf_dns == "wildcard":
        _validate_wildcard_dns(routes, public_acme=public_acme)
    basic_auth = _basic_auth(env)
    if basic_auth and basic_auth["password_secret"] in secrets.get("provider_profiles", {}):
        raise HostingRefusal("hosting_secret_profile_invalid",
                             "provider-backed values are restricted to their required Compose binding")
    if public_acme and basic_auth and basic_auth.get("bypass_ips"):
        raise HostingError("basic_auth.bypass_ips requires Cloudflare proxied hosting")
    from sandbox.hosting.edge_cache import EdgeCacheError, validate_policy
    try:
        cache_purge = validate_policy(
            cf.get("cache_purge"), routes=routes, proxied=cf.get("proxied"),
        )
    except EdgeCacheError as exc:
        raise HostingError(f"cloudflare.cache_purge is invalid ({exc.code})") from None
    cf = {**cf, "cache_purge": cache_purge}
    if external_dns is not None:
        cf["external_dns"] = external_dns
    # Spec 081: nothing hosted is indexed unless the environment says
    # `indexing: public`. Under the default, both front doors add
    # `X-Robots-Tag: noindex, nofollow, noarchive` to every response and `robots`
    # defaults to `deny`, which answers /robots.txt with `Disallow: /`. Under
    # `public`, `robots` defaults to `allow` (the application's own robots.txt).
    indexing = env.get("indexing", "noindex")
    if indexing not in {"noindex", "public"}:
        raise HostingError("indexing must be noindex or public")
    robots = env.get("robots", "allow" if indexing == "public" else "deny")
    if robots not in {"allow", "deny"}:
        raise HostingError("robots must be allow or deny")
    if robots == "allow" and indexing != "public":
        raise HostingError("robots: allow lets crawlers in; it needs `indexing: public` on the "
                           "environment (hosted targets are not indexed by default)")
    declared_ports = validate_declared_ports(env.get("ports"), stack=stack is not None)
    from sandbox.hosting import login_service
    try:
        login_declaration = login_service.parse_declaration(
            env.get("autologin"), routes=routes, compose=compose, secrets=secrets,
            share=env.get("share"))
        if login_declaration:
            login_service.revision_keys(_pushed_revision_keys(deploy))
    except login_service.LoginServiceError as exc:
        raise HostingError(str(exc)) from None
    capture = (login_declaration or {}).get("capture") or {}
    if secrets["required"].get(capture.get("credential_secret")) in secrets.get("provider_profiles", {}):
        raise HostingRefusal("hosting_secret_profile_invalid",
                             "provider-backed values are restricted to their required Compose binding")
    if login_service.is_private(login_declaration) and (env.get("cloudflare") or {}).get("proxied"):
        raise HostingError("login_service_invalid: share.private needs cloudflare.proxied: false, "
                           "so no Cloudflare cache can keep serving pages from before the site went "
                           "private")
    if cf.get("dns") == "wildcard" and login_service.is_private(login_declaration):
        raise HostingError("cloudflare.dns: wildcard does not support a private login "
                           "service yet; use cloudflare.dns: exact")
    if external_dns and login_service.is_private(login_declaration):
        # Sandbox cannot see what serves an externally managed name, so it cannot
        # promise that no cache keeps serving pages from before the site went private.
        raise HostingError("login_service_invalid: share.private cannot be combined with "
                           "cloudflare.external_dns; Sandbox cannot check what fronts "
                           + ", ".join(external_dns))
    if basic_auth and login_service.is_private(login_declaration):
        raise HostingError("login_service_invalid: share.private answers every non-gate hostname "
                           "with 404, so basic_auth has nothing to protect; remove one of them")
    if basic_auth and login_service.has_site_gate(login_declaration):
        # Caddy's basic_auth covers every served hostname, the gate's included.
        raise HostingError("login_service_invalid: basic_auth would put a password in front of the "
                           "site_gate hostname; remove one of them")
    normalized_compose = {
        **compose,
        "files": compose_paths,
        "build": build,
        "build_timeout_seconds": build_timeout_seconds,
    }
    site_baseline = None
    if "site_baseline" in env:
        from sandbox.hosting.baselines.models import BaselineError, Capability
        try:
            baseline = Capability.parse(env["site_baseline"])
            site_baseline = baseline.as_mapping()
        except BaselineError as exc:
            raise HostingRefusal("site_baseline_invalid", str(exc)) from None
        require_host_guard_check(baseline.guard_check)
        services = {compose["service"], *background_services, *init_services}
        if (baseline.wordpress_service != compose["service"]
                or baseline.database_service not in background_services
                or services != set(baseline.writers) | {baseline.database_service}
                or not set(init_services) <= set(baseline.writers) - {
                    baseline.wordpress_service, baseline.database_service}):
            raise HostingRefusal("site_baseline_unsupported",
                                 "baseline services must match the fixed WordPress/database/writer topology")
        if login_declaration:
            raise HostingRefusal("site_baseline_unsupported",
                                 "site baselines do not support generic login-service state")
    if login_declaration:
        # A background service gets start, health, and teardown from the
        # existing delivery path, with nothing special-cased for it.
        normalized_compose["background_services"] = [
            *background_services, login_service.SERVICE_NAME]
    return {"project_root": str(source_root), "source_root": str(source_root),
            "manifest_root": str(root),
            "source_root_nested": source_root_nested,
            "manifest_path": manifest.get("_manifest_path", str(root / "sandbox.hosting.yml")),
            "project": project, "environment": env_name,
            # The manifest chose it, not the caller; owner items refuse that.
            **({"environment_unnamed": True}
               if environment is None and secrets.get("provider_scope") == "owner" else {}),
            "compose": normalized_compose, "healthcheck": healthcheck, "routes": routes,
            "deploy": deploy, "cloudflare": cf, "secrets": secrets,
            "autologin": _autologin(env), "login_service": login_declaration,
            **({"site_baseline": site_baseline} if site_baseline is not None else {}),
            "basic_auth": basic_auth,
            "stack": ({key: value for key, value in stack.items() if key != "source_root"}
                      if stack is not None else None),
            "robots": robots, "indexing": indexing, "ports": declared_ports,
            "warnings": _fingerprint_warnings(deploy, secrets)}


def state_key(remote_name: str, validated: dict) -> str:
    """Stable key for one remote/project/environment deployment."""
    if not _SERVICE_RE.fullmatch(remote_name or ""):
        raise HostingError("remote name contains unsupported characters")
    return f"{remote_name}/{validated['project']}/{validated['environment']}"


def compose_project_name(validated: dict) -> str:
    """Compose project namespace that keeps environments and volumes isolated."""
    return f"sandbox-host-{validated['project']}-{validated['environment']}"


def load_host_state(path: Path | None = None) -> dict:
    """Read only Sandbox-managed host state; missing state is an empty mapping."""
    path = path or _STATE_FILE
    if not path.exists():
        state = {"version": 1, "hosts": {}}
    else:
        try:
            state = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError) as exc:
            raise HostingError(f"invalid managed-host state: {exc}") from exc
        if state.get("version") != 1 or not isinstance(state.get("hosts"), dict):
            raise HostingError("invalid managed-host state format")
    try:
        return layout.compose(state, layout.PartitionStore(path.parent))
    except layout.TargetStateError as exc:
        raise HostingError(f"invalid managed-host state: {exc}") from None


def save_host_state(state: dict, path: Path | None = None) -> None:
    """Atomically persist managed state without touching project manifests.

    Targets of a remote converted by ``sb host convert-state`` (spec 060) go
    to their own files; only the ones that changed since load are written.
    """
    path = path or _STATE_FILE
    if state.get("version") != 1 or not isinstance(state.get("hosts"), dict):
        raise HostingError("invalid managed-host state format")
    try:
        layout.persist(state, layout.PartitionStore(path.parent),
                       lambda legacy: _save_legacy_host_state(legacy, path))
    except layout.TargetStateError as exc:
        raise HostingError(f"could not save managed-host state: {exc}") from None


def _save_legacy_host_state(state: dict, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix="hosts-", suffix=".json", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as handle:
            json.dump(state, handle, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(temporary, path)
        try:
            path.chmod(0o600)
        except OSError:
            pass
    except OSError as exc:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise HostingError(f"could not save managed-host state: {exc}") from exc


UNPROVEN_PORT = "host summary has an existing allocation without matching saved/live authority"


def allocate_loopback_port(state: dict, key: str, *, observation=None,
                           require_observation: bool = False, owner=None,
                           gate_owner=None, gate_offset: int = 0,
                           same_target_keys=(), allow_reallocate: bool = False,
                           expected_old: int | None = None) -> int:
    """Allocate purely; absent observation is an OFFLINE provisional choice.

    Effect callers must set require_observation. same_target_keys is caller proof
    of aliases on this same physical target, not an alias-name equivalence guess.
    Reassignment requires an explicit permission AND matching expected old port;
    this function authorizes no effects and never changes state.
    """
    from sandbox.hosting import ports

    def refuse(message):
        raise HostingRefusal("hosting_port_conflict", message)

    def valid_port(value):
        if type(value) is not int or not 1 <= value <= 65535:
            refuse("invalid recorded loopback port")
        return value

    if getattr(state, "unreadable", None):
        refuse("a per-target hosting state file is unreadable")
    hosts = state.get("hosts", {})
    if not isinstance(hosts, dict):
        refuse("invalid hosting state")
    if require_observation and observation is None:
        refuse("a complete current host port observation is required")
    if type(gate_offset) is not int or gate_offset < 0:
        refuse("invalid gate port offset")
    if type(allow_reallocate) is not bool:
        refuse("invalid reassignment permission")
    if isinstance(same_target_keys, (str, bytes)):
        refuse("invalid same-target alias evidence")
    aliases = set(same_target_keys)
    aliases.add(key)
    suffix = key.split("/", 1)[-1]
    for alias in aliases:
        if type(alias) is not str or alias.split("/", 1)[-1] != suffix:
            refuse("alias does not name the same project/environment")
    if observation is not None:
        try:
            observation = ports.validate_snapshot(observation)
            live = ports.primary_ports(observation, owner)
        except ports.PortObservationError as exc:
            refuse(str(exc))
        if len(live) > 1:
            refuse("inconsistent live primary ports")
    else:
        live = set()
        if aliases != {key} or allow_reallocate:
            refuse("alias recovery/reassignment requires a host observation")
    recorded = set()
    used = set()
    for entry_key, entry in hosts.items():
        if not isinstance(entry, dict):
            refuse("malformed hosting reservation")
        value = entry.get("loopback_port")
        if value is None:
            continue
        value = valid_port(value)
        physical = ((entry.get("hosting_operation") or {}).get("evidence") or {}).get("machine_identity")
        if (observation is not None and isinstance(physical, str)
                and re.fullmatch(r"[0-9a-f]{24}", physical)
                and physical != observation["identity"]["target"]):
            if entry_key in aliases:
                refuse("alias machine disagrees with observed target")
            continue  # Proven distinct hosts have separate port namespaces.
        if entry_key in aliases:
            if entry_key != key and (owner is None or entry.get("compose_project") != owner["project"]):
                refuse("alias lacks matching Compose project metadata")
            if owner is not None and entry.get("compose_project", owner["project"]) != owner["project"]:
                refuse("recorded Compose identity disagrees with target")
            recorded.add(value)
        else:
            used.add(value)
        # Conservatively reserve every recorded target's possible gate, including
        # legacy records without a login declaration. This cannot free a bind.
        if gate_offset and entry_key not in aliases and value + gate_offset <= 65535:
            used.add(value + gate_offset)
    if len(recorded) > 1:
        refuse("inconsistent alias ports")
    if recorded and live and recorded != live:
        refuse("recorded port disagrees with live target primary mapping")
    if observation is not None:
        own_reservations = {row["port"] for row in observation["reservations"]
                            if row["project"] == owner["project"]}
        if len(own_reservations) > 1 or (own_reservations and (recorded or live) and own_reservations != (recorded or live)):
            refuse("host summary disagrees with target port")
        # A stopped/failed target summary must never silently move to a fresh
        # number when controller state is absent. Explicit recovery must pin it
        # from failure-bound evidence before calling this allocator.
        if own_reservations and not (recorded or live):
            refuse(f"{UNPROVEN_PORT} (port {next(iter(own_reservations))}). Check the apply reservation "
                   "and deployed revision with sb host status before retrying")
        # A summary alone is a reservation hint, never recovery authority.
        for row in observation["reservations"]:
            if row["project"] != owner["project"] or not (recorded or live):
                used.add(row["port"])
                if gate_offset:
                    used.add(row["port"] + gate_offset)
    pinned = next(iter(recorded or live), None)
    if pinned is not None and not _PORT_START <= pinned < _PORT_START + _PORT_COUNT:
        refuse("recorded/live primary port is outside the managed range")
    if observation is not None and gate_owner is not None:
        try:
            gate_ports = ports.primary_ports(observation, gate_owner)
        except ports.PortObservationError as exc:
            refuse(str(exc))
        if gate_ports and (pinned is None or gate_ports != {pinned + gate_offset}):
            refuse("live gate port disagrees with primary allocation")
    if allow_reallocate:
        if pinned is None or type(expected_old) is not int or expected_old != pinned:
            refuse("explicit reassignment requires the exact old port")
        used.add(pinned)
    elif expected_old is not None:
        refuse("expected old port requires explicit reassignment permission")

    def available(candidate):
        if candidate in used or (gate_owner is not None and candidate + gate_offset in used):
            return False
        if observation is not None:
            try:
                ports.check_pair(observation, candidate, owner,
                                 gate_owner=gate_owner, gate_offset=gate_offset)
            except ports.PortObservationError:
                return False
        return True

    if pinned is not None and not allow_reallocate:
        if not available(pinned):
            refuse(f"recorded/live TCP port {pinned} or its gate is occupied")
        return pinned
    offset = int(hashlib.sha256(key.encode()).hexdigest()[:8], 16) % _PORT_COUNT
    for index in range(_PORT_COUNT):
        candidate = _PORT_START + ((offset + index) % _PORT_COUNT)
        if STACK_PORT_START <= candidate < STACK_PORT_END:
            continue
        if available(candidate):
            return candidate
    refuse("no managed loopback ports are available")


def compose_override(validated: dict, loopback_port: int) -> str:
    """Minimal generated Compose override binding only the declared web service."""
    compose = validated["compose"]
    rendered = (
        "services:\n"
        f"  {compose['service']}:\n"
        "    ports:\n"
        f"      - \"127.0.0.1:{int(loopback_port)}:{int(compose['container_port'])}\"\n"
    )
    declaration = validated.get("login_service")
    if not declaration:
        return rendered
    from sandbox.hosting import login_service
    # Spec 081: the gate publishes its own managed loopback port, and the front
    # door sends every gate hostname there; the application keeps its port.
    from sandbox.hosting.owner_share_record import target_digest
    # The gate is a background service, so delivery checks it for the pushed
    # revision like every other one; it gets the keys the same way they do.
    return rendered + login_service.render_service(
        declaration, gate_port=login_service.gate_loopback_port(loopback_port),
        target_digest=target_digest(validated),
        source_revision_keys=_pushed_revision_keys(validated["deploy"]))


def _pushed_revision_keys(deploy: dict) -> list[str]:
    return sorted(key for key, provider in deploy.get("derived_environment", {}).items()
                  if provider == "pushed_commit_sha")


def resolve_environment(validated: dict, source_values: dict[str, str],
                        pushed_commit_sha: str | None = None) -> dict[str, str]:
    """Resolve private inputs once; only the derived digest is safe to disclose."""
    values = dict(validated["secrets"]["values"])
    for container_key, source_key in {**validated["secrets"]["required"],
                                      **validated["secrets"]["generated"]}.items():
        value = source_values.get(source_key)
        if not value:
            raise HostingError(f"required hosting secret is missing: {source_key}")
        values[container_key] = value
    derived = validated["deploy"].get("derived_environment", {})
    if any(provider == "pushed_commit_sha" for provider in derived.values()):
        if not isinstance(pushed_commit_sha, str) or not re.fullmatch(r"[0-9a-f]{40}", pushed_commit_sha):
            raise HostingError("pushed_commit_sha must be an exact lowercase 40-hex commit SHA")
    for container_key, provider in derived.items():
        if provider == "pushed_commit_sha":
            values[container_key] = pushed_commit_sha
        else:
            # Names and modes are framed too. Presence never serializes token contents.
            frame = [[name, mode, bool(values.get(name)) if mode == "presence"
                      else values[name]] for name, mode in sorted(provider["inputs"].items())]
            encoded = json.dumps(frame, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
            values[container_key] = hmac.new(
                b"sandbox.build-secret-fingerprint.v1", encoded, hashlib.sha256,
            ).hexdigest()[:32]
    return values


def render_env_file(validated: dict, source_values: dict[str, str],
                    pushed_commit_sha: str | None = None) -> str:
    """Render private Compose input; callers must keep this file and its inputs private."""
    values = resolve_environment(validated, source_values, pushed_commit_sha)
    return "".join(f"{key}={shlex.quote(value)}\n" for key, value in sorted(values.items()))


def _php_squote(value: str) -> str:
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def render_autologin_mu_plugin(token_hash: str, user: str, expires_at: int) -> str:
    """Render the bounded WordPress handler; register the hash separately after install."""
    if not re.fullmatch(r"[0-9a-f]{64}", token_hash):
        raise HostingError("autologin token hash must be a SHA-256 hex digest")
    if expires_at <= int(time.time()):
        raise HostingError("autologin expiry must be in the future")
    from sandbox.hosting.autologin import render_plugin
    return render_plugin()


def render_permanent_autologin_mu_plugin(token_hash: str, user: str, origin: str) -> str:
    """Render reusable WordPress login without putting its key in request URLs."""
    if not isinstance(token_hash, str) or not re.fullmatch(r"[0-9a-f]{64}", token_hash):
        raise HostingError("autologin token hash must be a SHA-256 hex digest")
    try:
        parsed = urllib.parse.urlsplit(origin)
        host = normalize_hostname(parsed.hostname or "", wildcard=False)
        port = parsed.port
        authority = host + (f":{port}" if port is not None and port != 443 else "")
        if origin != f"https://{authority}":
            raise ValueError("noncanonical origin")
    except (ValueError, TypeError, AttributeError):
        raise HostingError("permanent autologin requires a canonical https origin") from None
    hosts = f"array( {_php_squote(authority)}" + (f", {_php_squote(host + ':443')}" if port is None else "") + " )"
    return f"""<?php
/** Generated by Sandbox hosting. Replace this helper to revoke its permanent key. */
defined( 'ABSPATH' ) || exit;
define( 'SANDBOX_HOST_AUTOLOGIN_HASH', {_php_squote(token_hash)} );
define( 'SANDBOX_HOST_AUTOLOGIN_USER', {_php_squote(user)} );
define( 'SANDBOX_HOST_AUTOLOGIN_ORIGIN', {_php_squote(origin)} );

add_action( 'init', static function () {{
    if ( ! isset( $_GET['sandbox_autologin'] ) ) {{
        return;
    }}
    nocache_headers();
    header( 'Referrer-Policy: same-origin' );
    header( 'X-Robots-Tag: noindex, nofollow, noarchive' );
    header( 'X-Content-Type-Options: nosniff' );
    if ( ! is_ssl() || ! in_array( $_SERVER['HTTP_HOST'] ?? '', {hosts}, true )
        || ! is_string( $_GET['sandbox_autologin'] ) || wp_unslash( $_GET['sandbox_autologin'] ) !== 'permanent' ) {{
        status_header( 403 );
        wp_die( 'This Sandbox login link is invalid.' );
    }}
    $method = $_SERVER['REQUEST_METHOD'] ?? '';
    if ( $method === 'HEAD' ) {{
        exit;
    }}
    if ( $method === 'GET' ) {{
        $nonce = base64_encode( random_bytes( 18 ) );
        header( "Content-Security-Policy: default-src 'none'; script-src 'nonce-$nonce'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'" );
        header( 'Content-Type: text/html; charset=utf-8' );
        echo '<!doctype html><title>Development login</title><p id="message">Opening WordPress...</p><script nonce="' . esc_attr( $nonce ) . '">';
        echo "const token=location.hash.match(/^#sandbox_autologin=([A-Za-z0-9_-]{{43}})$/);history.replaceState(null,'',location.pathname+location.search);if(token){{const form=document.createElement('form');form.method='POST';form.action=location.pathname+location.search;const input=document.createElement('input');input.type='hidden';input.name='sandbox_autologin_token';input.value=token[1];form.append(input);document.body.append(form);form.submit();}}else{{document.getElementById('message').textContent='Open the complete login link.';}}";
        echo '</script><noscript>JavaScript is required to use this login link.</noscript>';
        exit;
    }}
    if ( $method !== 'POST' || ( $_SERVER['HTTP_ORIGIN'] ?? '' ) !== SANDBOX_HOST_AUTOLOGIN_ORIGIN
        || ( isset( $_SERVER['HTTP_SEC_FETCH_SITE'] ) && $_SERVER['HTTP_SEC_FETCH_SITE'] !== 'same-origin' ) ) {{
        status_header( 403 );
        wp_die( 'This Sandbox login link is invalid.' );
    }}
    $token = is_string( $_POST['sandbox_autologin_token'] ?? null ) ? wp_unslash( $_POST['sandbox_autologin_token'] ) : '';
    if ( ! preg_match( '/\\A[A-Za-z0-9_-]{{43}}\\z/D', $token )
        || ! hash_equals( SANDBOX_HOST_AUTOLOGIN_HASH, hash( 'sha256', $token ) ) ) {{
        status_header( 403 );
        wp_die( 'This Sandbox login link is invalid.' );
    }}
    $user = get_user_by( 'login', SANDBOX_HOST_AUTOLOGIN_USER );
    if ( ! $user ) {{
        status_header( 403 );
        wp_die( 'The configured Sandbox login user is unavailable.' );
    }}
    wp_set_current_user( $user->ID );
    wp_set_auth_cookie( $user->ID, false, true );
    wp_safe_redirect( is_multisite() ? network_admin_url() : admin_url() );
    exit;
}}, 1 );
"""


def autologin_base(validated: dict) -> str:
    """The sign-in link without its ``#token`` fragment."""
    primary = next(route["hostname"] for route in validated["routes"] if route.get("primary"))
    query = urllib.parse.urlencode({"sandbox_autologin": "1"})
    request_path = validated.get("autologin", {}).get("request_path", "/")
    return f"https://{primary}{request_path}?{query}"


def autologin_url(validated: dict, token: str, expires_at: int, *, permanent: bool = False) -> str:
    if permanent:
        primary = next(route["hostname"] for route in validated["routes"] if route.get("primary"))
        request_path = validated.get("autologin", {}).get("request_path", "/")
        return f"https://{primary}{request_path}?sandbox_autologin=permanent#sandbox_autologin={token}"
    return f"{autologin_base(validated)}#{token}"


def render_compose_command(validated: dict, source_dir: str, override_path: str) -> str:
    """Render a shell-safe remote Compose command for the declared services only."""
    compose = validated["compose"]
    files = ["docker", "compose", "-p", compose_project_name(validated)]
    for file_name in compose["files"]:
        files.extend(["-f", str(Path(source_dir) / file_name)])
    files.extend(["-f", override_path, "up", "-d", "--remove-orphans"])
    files.extend(compose.get("init_services", []))
    files.append(compose["service"])
    files.extend(compose.get("background_services", []))
    return " ".join(shlex.quote(part) for part in files)


def desired_runtime(validated: dict, remote_name: str, state: dict | None = None, *,
                    observation=None, require_observation: bool = False,
                    same_target_keys=(), allow_reallocate: bool = False,
                    expected_old: int | None = None) -> dict:
    """Produce a complete, mutation-free desired runtime record for plan/apply."""
    state = state or {"version": 1, "hosts": {}}
    key = state_key(remote_name, validated)
    compose = validated["compose"]
    owner = {"project": compose_project_name(validated), "service": compose["service"],
             "container_port": compose["container_port"]}
    from sandbox.hosting import login_service
    gate_owner = ({"project": owner["project"], "service": login_service.SERVICE_NAME,
                   "container_port": login_service.INTERNAL_PORT}
                  if validated.get("login_service") else None)
    port = allocate_loopback_port(
        state, key, observation=observation, require_observation=require_observation,
        owner=owner, gate_owner=gate_owner, gate_offset=login_service.GATE_PORT_OFFSET,
        same_target_keys=same_target_keys, allow_reallocate=allow_reallocate,
        expected_old=expected_old)
    services = [
        {"name": compose["service"], "role": "primary"},
        *({"name": name, "role": "init"}
          for name in compose.get("init_services", [])),
        *({"name": name, "role": "background"}
          for name in compose.get("background_services", [])),
    ]
    runtime = {
        "key": key,
        "port_observation": "observed" if observation is not None else "provisional",
        "compose_project": compose_project_name(validated),
        "services": services,
        "loopback_port": port,
        "compose_override": compose_override(validated, port),
        "caddyfile": caddyfile(validated, port, redact_basic_auth=True),
        "basic_auth_enabled": bool(validated.get("basic_auth")),
        "routes": validated["routes"],
        "records": [],
        "certificate_hostnames": [route["hostname"] for route in validated["routes"]],
        "healthcheck": validated["healthcheck"],
        "min_free_disk_mb": validated["deploy"]["min_free_disk_mb"],
    }
    derived = validated["deploy"].get("derived_environment", {})
    if derived:
        runtime["derived_environment"] = [
            {"key": key, "provider": provider if isinstance(provider, str) else provider["provider"],
             "resolved_at_apply": True}
            for key, provider in sorted(derived.items())
        ]
    return runtime


def apply_with_rollback(apply, rollback) -> None:
    """Run a guarded mutation and attempt every rollback step on failure.

    A routing restore must not be skipped merely because an earlier DNS restore
    failed.  Preserve the original apply exception when rollback succeeds; if
    it does not, report the original failure plus every rollback failure.
    """
    try:
        apply()
    except Exception as apply_error:
        steps = (rollback,) if callable(rollback) else tuple(rollback)
        failures: list[Exception] = []
        for step in steps:
            try:
                step()
            except Exception as rollback_error:
                failures.append(rollback_error)
        if failures:
            details = "; ".join(str(error) or type(error).__name__ for error in failures)
            raise HostingError(
                f"hosting apply failed: {apply_error}; rollback failures: {details}"
            ) from apply_error
        raise


def caddyfile(validated: dict, port: int, cert_path: str | None = None,
              key_path: str | None = None, basic_auth_hash: str | None = None,
              *, redact_basic_auth: bool = False) -> str:
    """Render the served + redirect site blocks.

    `robots: "deny"` prepends a `/robots.txt` handler that answers `Disallow: /`
    for every served hostname, ahead of the proxy. Spec 081 makes it the default
    unless `indexing: public`, and adds a deferred `X-Robots-Tag` to every site
    block, so no response of a hosted target is indexed (ephemeral preview routes
    deny robots too; see `_remote._caddy_proxy_command`).

    Gate hostnames (every login-service entry, `share.hostname` included) go to the
    gate's own loopback port. With `share.private`, every other served hostname
    answers 404 here and never reaches the application.
    """
    from sandbox.hosting import login_service
    declaration = validated.get("login_service")
    gate = login_service.gate_hostnames(declaration)
    private = login_service.is_private(declaration)
    served = [r["hostname"] for r in validated["routes"] if r["mode"] == "serve"]
    app_hosts = [host for host in served if host not in gate]
    gate_hosts = [host for host in served if host in gate]
    # Spec 081 private closure: a deny route answers 404 on every name, the gate's too.
    deny = bool(validated.get("route_deny"))
    if deny and not private:
        raise HostingError("route_deny renders only for a share.private target")
    robots = _ROBOTS_DENY_BLOCK if validated.get("robots") == "deny" else ""
    noindex = _NOINDEX_HEADER_BLOCK if validated.get("indexing", "noindex") != "public" else ""
    route_tag = route_tag_lines(validated)
    if route_tag:
        noindex += f"    header {{\n        defer\n        {ROUTE_TAG_HEADER} \"{route_tag}\"\n    }}\n"
    tls = f"    tls {cert_path} {key_path}\n" if cert_path and key_path else ""
    auth = validated.get("basic_auth")
    if auth and basic_auth_hash is None and not redact_basic_auth:
        raise HostingError("basic_auth requires a generated Caddy password hash")
    if auth and basic_auth_hash is not None and not basic_auth_hash.startswith("$"):
        raise HostingError("basic_auth_hash must be a Caddy password hash")

    wp_autologin = validated.get("autologin")
    opener_matcher = opener_handle = ""
    if (not private and app_hosts and isinstance(wp_autologin, dict)
            and isinstance(wp_autologin.get("request_path"), str)):
        from sandbox.hosting import autologin as _autologin
        opener_matcher, opener_handle = _autologin.caddy_opener_parts(wp_autologin["request_path"])
    has_bypass = bool(auth and (auth.get("bypass_paths") or auth.get("bypass_routes") or auth.get("bypass_ips")))

    def basic_for(upstream: int, *, include_opener: bool = False) -> tuple[str, bool]:
        if not auth or basic_auth_hash is None:
            return "", False
        # The gate's credential is for Caddy alone; forwarding it makes an
        # upstream app that reads Authorization reject every request.
        auth_block = ("        basicauth {\n"
                      f"            {auth['username']} {basic_auth_hash}\n"
                      "        }\n"
                      "        request_header -Authorization\n")
        bypass_handlers = ""
        if auth.get("bypass_paths"):
            public_paths = " ".join(auth["bypass_paths"])
            bypass_handlers += ("    @basic_auth_public_paths {\n"
                                "        method GET\n"
                                f"        path {public_paths}\n"
                                "    }\n"
                                "    handle @basic_auth_public_paths {\n"
                                f"        reverse_proxy 127.0.0.1:{int(upstream)}\n"
                                "    }\n")
        for index, route in enumerate(auth.get("bypass_routes", [])):
            matcher_name = f"basic_auth_public_route_{index}"
            methods = " ".join(route["methods"])
            if "path" in route:
                path_matcher = f"        path {route['path']}\n"
            else:
                pattern = _basic_auth_route_pattern(route["path_template"])
                path_matcher = f"        path_regexp {matcher_name} {pattern}\n"
            bypass_handlers += (f"    @{matcher_name} {{\n"
                                f"        method {methods}\n"
                                f"{path_matcher}"
                                "    }\n"
                                f"    handle @{matcher_name} {{\n"
                                f"        reverse_proxy 127.0.0.1:{int(upstream)}\n"
                                "    }\n")
        for index, bypass_ip in enumerate(auth.get("bypass_ips", [])):
            trusted_proxies = " ".join(_CLOUDFLARE_PROXY_CIDRS)
            bypass_handlers += (f"    @basic_auth_bypass_{index} {{\n"
                                f"        remote_ip {trusted_proxies}\n"
                                f"        header CF-Connecting-IP {bypass_ip}\n"
                                "    }\n"
                                f"    handle @basic_auth_bypass_{index} {{\n"
                                f"        reverse_proxy 127.0.0.1:{int(upstream)}\n"
                                "    }\n")
        if bypass_handlers:
            fallback_proxy = f"        reverse_proxy 127.0.0.1:{int(upstream)}\n"
            if include_opener and opener_handle:
                nested_opener = "".join(
                    f"    {line}\n" if line else "\n"
                    for line in opener_handle.splitlines()
                )
                fallback_proxy = (
                    f"{nested_opener}"
                    "        handle {\n"
                    f"            reverse_proxy 127.0.0.1:{int(upstream)}\n"
                    "        }\n"
                )
            return (bypass_handlers + "    handle {\n"
                    f"{auth_block}"
                    f"{fallback_proxy}"
                    "    }\n"), (include_opener and bool(opener_handle))
        return ("    basicauth {\n"
                f"        {auth['username']} {basic_auth_hash}\n"
                "    }\n"
                "    request_header -Authorization\n"), False

    # Cloudflare supplies this header only when it is the immediate peer.
    # Direct-origin callers can set it themselves, so remove it before every
    # served route (including Basic Auth bypass routes) reaches the app.
    untrusted_peer = ("    @sandbox_untrusted_cloudflare_peer not remote_ip "
                      + " ".join(_CLOUDFLARE_PROXY_CIDRS) + "\n"
                      "    request_header @sandbox_untrusted_cloudflare_peer -CF-Connecting-IP\n")

    def site(hosts: list[str], basic_info: tuple[str, bool] | str, upstream: int | None,
             *, matcher: str = "", handler: str = "") -> str:
        basic, proxy_emitted = basic_info if isinstance(basic_info, tuple) else (basic_info, False)
        if proxy_emitted:
            proxy = ""
        elif upstream is None:
            proxy = "    respond 404\n"
        elif handler:
            proxy = (
                f"{handler}"
                "    handle {\n"
                f"        reverse_proxy 127.0.0.1:{int(upstream)}\n"
                "    }\n"
            )
        else:
            proxy = f"    reverse_proxy 127.0.0.1:{int(upstream)}\n"
        if robots:
            # Everything but the site-level `tls` and matchers moves inside a catch-all handle,
            # so the robots handler and the rest are mutually exclusive routes
            # rather than two candidates for the same request.
            body = "".join(f"    {line}\n" if line else "\n"
                           for line in (basic + proxy).splitlines())
            return (f"{', '.join(hosts)} {{\n{tls}{noindex}{untrusted_peer}{matcher}{robots}"
                    f"    handle {{\n{body}    }}\n}}\n")
        return f"{', '.join(hosts)} {{\n{untrusted_peer}{matcher}{noindex}{basic}{tls}{proxy}}}\n"

    blocks = []
    if app_hosts:
        if private:
            blocks.append(site(app_hosts, ("", False), None))
        else:
            basic_info = basic_for(port, include_opener=bool(opener_handle and has_bypass))
            blocks.append(site(app_hosts, basic_info, port,
                               matcher=opener_matcher,
                               handler="" if (has_bypass and auth and basic_auth_hash is not None) else opener_handle))
    if gate_hosts:
        gate_port = login_service.gate_loopback_port(port)
        blocks.append(site(gate_hosts, ("", False), None) if deny
                      else site(gate_hosts, basic_for(gate_port), gate_port))
    for route in validated["routes"]:
        if route["mode"] == "redirect":
            # share.private: a redirect alias would announce the primary, so it answers 404 too.
            answer = "respond 404" if private else f"redir {route['target']}{{uri}} 308"
            blocks.append(f"{route['hostname']} {{\n{noindex}    {answer}\n}}\n")
    rendered = "\n".join(blocks)
    return mark_private_route(rendered) if private else rendered


def desired_plan(validated: dict, origin_ipv4: str | None, origin_ipv6: str | None = None) -> dict:
    addresses = [a for a in [origin_ipv4, origin_ipv6] if a]
    proxied = validated["cloudflare"]["proxied"]
    external = set(external_dns_hostnames(validated))
    if (validated.get("dns_coverage") or {}).get("mode") == "shared" or \
            dns_mode(validated) == "wildcard":
        records = []
    else:
        records = [{"hostname": r["hostname"], "address": a, "proxied": proxied,
                    "mode": r["mode"], "target": r.get("target")}
                   for r in validated["routes"] if r["hostname"] not in external
                   for a in addresses]
    plan = {"project": validated["project"], "environment": validated["environment"],
            "warnings": _fingerprint_warnings(validated["deploy"], validated["secrets"]),
            "routes": validated["routes"], "records": records,
            "certificate_hostnames": [r["hostname"] for r in validated["routes"]],
            "ssl_mode": "strict" if proxied else None,
            "edge_cache_purge": (validated.get("cloudflare") or {}).get("cache_purge")}
    if external:
        plan["external_dns"] = sorted(external)
    return plan
