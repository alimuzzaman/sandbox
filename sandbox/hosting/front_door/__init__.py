"""Remote front-door contract: which web server owns a remote's public 80/443.

The manifest below is the only place a front-door mode is declared. A remote
records its mode once (``front_door`` in its registration, written through
``_remote.put_remote``); every routing caller resolves the mode with
:func:`front_door_mode` and checks a capability with :func:`require_capability`
before it makes any remote change.

``caddy`` is the default and is the unchanged historical path: Sandbox installs
Caddy and lets it own public 80/443. ``nginx`` is opt-in: a host-incumbent nginx
(for example a control panel's) stays the front door and Sandbox only manages
its own ``/etc/nginx/conf.d/sandbox-*.conf`` files. See docs/remote-hosting.md
("nginx front door").
"""
from __future__ import annotations

from dataclasses import dataclass


class FrontDoorError(RuntimeError):
    """A finite, actionable front-door refusal."""

    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(f"{code}: {message}")


@dataclass(frozen=True)
class FrontDoorDeclaration:
    mode: str
    default: bool
    capabilities: frozenset
    summary: str


# Routing surfaces a remote front door can serve.
HOST_ROUTES = "host_routes"            # sb host plan/apply
CONTROL_ROUTE = "control_route"        # HTTPS MCP control endpoint (provision/up)
INSTANCE_ROUTES = "instance_routes"    # sb deploy --expose (+ aliases)
PREVIEW_ROUTES = "preview_routes"      # sb preview
ZONE_COVERAGE = "zone_coverage"        # sb remote coverage / wildcard subdomain hosting
TAILNET_NAMES = "tailnet_names"        # sb host tailnet-name (spec 078)

CAPABILITIES = (HOST_ROUTES, CONTROL_ROUTE, INSTANCE_ROUTES, PREVIEW_ROUTES, ZONE_COVERAGE,
                TAILNET_NAMES)

FRONT_DOOR_MANIFEST: tuple[FrontDoorDeclaration, ...] = (
    FrontDoorDeclaration(
        "caddy", True, frozenset({HOST_ROUTES, CONTROL_ROUTE, INSTANCE_ROUTES, PREVIEW_ROUTES}),
        "Sandbox installs Caddy and Caddy owns public 80/443"),
    FrontDoorDeclaration(
        "nginx", False, frozenset({HOST_ROUTES, CONTROL_ROUTE, ZONE_COVERAGE, TAILNET_NAMES}),
        "a host-incumbent nginx owns 80/443; Sandbox manages only its own "
        "/etc/nginx/conf.d/sandbox-*.conf files"),
)

DEFAULT_FRONT_DOOR = next(item.mode for item in FRONT_DOOR_MANIFEST if item.default)

# Front doors whose adapter has incarnation-bound instance-route primitives
# (RexEnv slice 4, docs/research/rexenv-runtime.md section 8). This is not the
# manifest: the instance-route callers in core/_remote.py still write Caddy
# files, so require_capability keeps refusing instance_routes on nginx, before
# any side effect, until those callers dispatch through instance_route_adapter.
INSTANCE_ROUTE_ADAPTERS = {"nginx": "sandbox.hosting.front_door.nginx"}


def declaration(mode: str) -> FrontDoorDeclaration:
    for item in FRONT_DOOR_MANIFEST:
        if item.mode == mode:
            return item
    raise FrontDoorError(
        "front_door_unknown",
        f"unknown front door {mode!r}; choose one of "
        + ", ".join(item.mode for item in FRONT_DOOR_MANIFEST))


def validate_mode(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise FrontDoorError("front_door_unknown", "front door must be a mode name")
    return declaration(value.strip().lower()).mode


def front_door_mode(entry: dict | None) -> str:
    """Resolve a registered remote's front door; unrecorded means the default."""
    from sandbox.hosting.endpoints.models import OwnerLocal
    if isinstance(entry, OwnerLocal):
        return validate_mode(entry.policy.front_door)
    raw = (entry or {}).get("front_door")
    if raw is None:
        if (entry or {}).get('joined') is True and (entry or {}).get('control_access') == 'tailnet':
            name = (entry or {}).get('_remote_name') or 'NAME'
            raise FrontDoorError('joined_profile_unavailable',
                'admitted control access is available but the existing front-door profile is not proven; no routing changes were attempted. '
                f'It is recorded on first use once Tailscale SSH to this remote works; `sb remote service status {name} --json` shows ssh_access')
        return DEFAULT_FRONT_DOOR
    return validate_mode(raw)


def require_capability(entry: dict | None, capability: str) -> str:
    """Refuse before any side effect when the remote's front door lacks a surface."""
    if capability not in CAPABILITIES:
        raise ValueError(f"unknown front-door capability {capability!r}")
    mode = front_door_mode(entry)
    if capability not in declaration(mode).capabilities:
        raise FrontDoorError(
            "front_door_capability_unavailable",
            f"this remote's {mode} front door does not support {capability} yet; "
            f"use a remote whose front door is "
            + " or ".join(item.mode for item in FRONT_DOOR_MANIFEST
                          if capability in item.capabilities)
            + " for this surface (see docs/remote-hosting.md, nginx front door)")
    return mode


def instance_route_adapter(entry: dict | None):
    """The module holding a remote's incarnation-bound instance-route primitives.

    Resolves the remote's front door like :func:`require_capability` and
    refuses before any side effect when that front door has none. Caddy's
    per-hostname instance routes live in ``sandbox.core._remote``.
    """
    import importlib
    mode = front_door_mode(entry)
    target = INSTANCE_ROUTE_ADAPTERS.get(mode)
    if target is None:
        raise FrontDoorError(
            "front_door_capability_unavailable",
            f"this remote's {mode} front door has no incarnation-bound instance routes; "
            "use a remote whose front door is "
            + " or ".join(sorted(INSTANCE_ROUTE_ADAPTERS))
            + " (see docs/research/rexenv-runtime.md, section 6)")
    return importlib.import_module(target)


def manifest_summary() -> list[dict]:
    return [{"mode": item.mode, "default": item.default,
             "capabilities": sorted(item.capabilities), "summary": item.summary}
            for item in FRONT_DOOR_MANIFEST]
