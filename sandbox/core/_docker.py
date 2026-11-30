from __future__ import annotations
import argparse
import contextlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Mapping
import types as _types
from contextlib import contextmanager
import io
import threading
import time
from contextlib import redirect_stdout, redirect_stderr


def _valid_server(server: str) -> str:
    s = str(server or "nginx").strip().lower()
    if s not in SERVERS:
        die(f"unknown server '{server}'. Choose from: {', '.join(SERVERS)}.")
    return s


def _server_runtime(server: str) -> dict:
    """Per-server container facts shared by the web service AND the wpcli
    service: where WP files live inside the container, and which uid owns
    them. The official wordpress images (apache/fpm/cli) run as www-data=33
    and serve from /var/www/html; OpenLiteSpeed serves from a different
    docroot and runs as uid 1000.
    """
    if server == "litespeed":
        return {"docroot": "/var/www/vhosts/localhost/html", "uid": "1000:1000"}
    # apache + nginx both use the official wordpress image layout.
    return {"docroot": "/var/www/html", "uid": "33:33"}


def compose_file(instance: str) -> Path:
    """Per-instance generated compose file path."""
    return COMPOSE_DIR / f"{instance}.yml"


def _extra_vol_lines(inst_cfg: dict, indent: int = 6, ro: bool = True) -> str:
    """Extra bind-mount lines for paths in inst_cfg["extra_mounts"].

    Injected into every service tier so symlinks to sources outside
    plugins_home (e.g. a plugin repo at ~/Sites/git/templately) resolve
    inside the container. Without these mounts the symlinks are dangling
    and WP silently skips the plugins. Local source mounts are guest-read-only
    so WordPress cannot write back into a host checkout."""
    mounts = inst_cfg.get("extra_mounts") or []
    if not mounts:
        return ""
    pad = " " * indent
    suffix = ":ro" if ro else ""
    return "\n" + "\n".join(f"{pad}- {m}:{m}{suffix}" for m in mounts)


def _canonical_bind_path(value: object) -> str | None:
    """Return one absolute host path without creating or modifying it."""
    if not isinstance(value, str) or not value or not os.path.isabs(value):
        return None
    try:
        return str(Path(value).expanduser().resolve())
    except (OSError, RuntimeError):
        return None


def _source_mount_services(server: str) -> tuple[str, ...]:
    """Return every Docker web plane expected to see project source binds."""
    if server == "nginx":
        return ("wp", "nginx")
    return ("wp",)


def attest_source_mounts(instance: str, server: str,
                         desired_sources: object) -> dict[str, object]:
    """Compare the live read-only source self-binds with the desired set.

    This is deliberately a Docker-inspect-only observation.  It must run before
    the ready ``ensure`` path refreshes any state, so incomplete observation is
    a typed refusal rather than a reason to regenerate Compose or retry a boot.
    The all-containers query also lets the caller distinguish a stopped,
    otherwise identifiable instance from a Docker state that cannot be read.
    Paths and container details stay internal: callers receive only a stable
    code plus an explicit, non-destructive ``sb apply`` remedy.
    """
    if server == "herd":
        return {"ok": True}
    if not isinstance(desired_sources, (list, tuple, set, frozenset)):
        return {"ok": False, "code": "instance_mount_state_unavailable"}
    expected: set[str] = set()
    for source in desired_sources:
        canonical = _canonical_bind_path(source)
        if canonical is None:
            return {"ok": False, "code": "instance_mount_state_unavailable"}
        expected.add(canonical)

    project = project_name(instance)
    for service in _source_mount_services(server):
        try:
            listed = run(
                ["docker", "ps", "-a", "-q",
                 "--filter", f"label=com.docker.compose.project={project}",
                 "--filter", f"label=com.docker.compose.service={service}"],
                check=False, capture=True, timeout=10,
            )
        except (OSError, subprocess.SubprocessError):
            return {"ok": False, "code": "instance_mount_state_unavailable"}
        if getattr(listed, "returncode", 1) != 0:
            return {"ok": False, "code": "instance_mount_state_unavailable"}
        identifiers = [item.strip() for item in (getattr(listed, "stdout", "") or "").splitlines()
                       if item.strip()]
        if len(identifiers) == 0:
            return {"ok": False, "code": "instance_runtime_stopped"}
        if len(identifiers) != 1:
            return {"ok": False, "code": "instance_mount_state_unavailable"}
        try:
            inspected = run(["docker", "inspect", identifiers[0]], check=False,
                            capture=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            return {"ok": False, "code": "instance_mount_state_unavailable"}
        if getattr(inspected, "returncode", 1) != 0:
            return {"ok": False, "code": "instance_mount_state_unavailable"}
        try:
            rows = json.loads(getattr(inspected, "stdout", "") or "")
        except (TypeError, ValueError, json.JSONDecodeError):
            return {"ok": False, "code": "instance_mount_state_unavailable"}
        if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], Mapping):
            return {"ok": False, "code": "instance_mount_state_unavailable"}
        state = rows[0].get("State")
        if not isinstance(state, Mapping):
            return {"ok": False, "code": "instance_mount_state_unavailable"}
        status = state.get("Status")
        if not isinstance(status, str):
            return {"ok": False, "code": "instance_mount_state_unavailable"}
        if status.lower() != "running":
            return {"ok": False, "code": "instance_runtime_stopped"}
        mounts = rows[0].get("Mounts")
        if not isinstance(mounts, list):
            return {"ok": False, "code": "instance_mount_state_unavailable"}
        observed: dict[str, bool] = {}
        for mount in mounts:
            if not isinstance(mount, Mapping) or not isinstance(mount.get("Type"), str):
                return {"ok": False, "code": "instance_mount_state_unavailable"}
            if mount["Type"] != "bind":
                continue
            source = _canonical_bind_path(mount.get("Source"))
            destination = _canonical_bind_path(mount.get("Destination"))
            writable = mount.get("RW")
            if source is None or destination is None or not isinstance(writable, bool):
                return {"ok": False, "code": "instance_mount_state_unavailable"}
            if source == destination:
                if source in observed:
                    return {"ok": False, "code": "instance_mount_drift",
                            "drift": {"service": service, "duplicate": 1}}
                observed[source] = writable
        if set(observed) != expected or any(observed[source] for source in expected):
            # Counts only: paths stay internal, but which kind of mismatch it
            # is decides whether `sb apply` or the project config is the fix.
            return {"ok": False, "code": "instance_mount_drift", "drift": {
                "service": service,
                "missing": len(expected - set(observed)),
                "undeclared": len(set(observed) - expected),
                "writable": sum(1 for source in expected if observed.get(source)),
            }}
    return {"ok": True}


def _config_extra_php(inst_cfg: dict, docroot: str = "/var/www/html") -> str:
    """The WORDPRESS_CONFIG_EXTRA PHP block: typed define()s for the merged
    sandbox + project constants, plus (when multisite is configured) the
    network constants gated on the conversion marker file. Every define is
    defined()-guarded so literal constants that wp-cli wrote into
    wp-config.php (multisite-convert, litespeed pinning) never double-define.
    Living in the compose env is what lets a changed constant take effect on
    `sb apply` without editing wp-config.php: the generated wp-config.php reads
    this block at request time. The official entrypoint creates wp-config.php
    only when it is missing; it never rewrites an existing one, so literals a
    plugin or `wp config set` writes there persist across restarts."""
    lines = [f"defined('{k}') || define('{k}', {_php_literal(v)});"
             for k, v in _merged_wp_config(inst_cfg).items()]
    mode = _multisite_mode(inst_cfg)
    if mode:
        sub = "true" if mode == "subdomain" else "false"
        lines += [
            f"if (file_exists('{docroot}/{MULTISITE_MARKER}')) {{",
            "    defined('WP_ALLOW_MULTISITE') || define('WP_ALLOW_MULTISITE', true);",
            "    defined('MULTISITE') || define('MULTISITE', true);",
            f"    defined('SUBDOMAIN_INSTALL') || define('SUBDOMAIN_INSTALL', {sub});",
            f"    defined('DOMAIN_CURRENT_SITE') || define('DOMAIN_CURRENT_SITE', '{_site_host(inst_cfg)}');",
            "    defined('PATH_CURRENT_SITE') || define('PATH_CURRENT_SITE', '/');",
            "    defined('SITE_ID_CURRENT_SITE') || define('SITE_ID_CURRENT_SITE', 1);",
            "    defined('BLOG_ID_CURRENT_SITE') || define('BLOG_ID_CURRENT_SITE', 1);",
            "    $base = '/';",
            "}",
        ]
    lines += _alias_url_php(inst_cfg)
    return "\n".join(lines)


def _alias_url_php(inst_cfg: dict) -> list[str]:
    """PHP that makes WP_HOME/WP_SITEURL follow the request host — but ONLY
    when that host is a declared alias of this instance.

    Constants, not an `option_home` filter: they are read before plugins load,
    so login redirects, enqueued asset URLs, and the REST root all follow the
    alias, which an mu-plugin hooking the option would miss.

    $_SERVER['HTTP_HOST'] is attacker-controlled, so it is matched against the
    declared alias list and nothing else. Anything unrecognized — a spoofed
    Host, the instance's own primary domain, or wp-cli, which sets no HTTP_HOST
    at all — leaves both constants undefined, and WP falls back to the home and
    siteurl options exactly as it does today. That is what keeps this additive:
    the primary hostname's behavior is untouched, and a forged Host cannot
    rewrite the URL WordPress prints into a password-reset mail.

    The scheme comes from X-Forwarded-Proto when the direct HTTPS flag is
    absent, because Caddy (and, on a remote, Cloudflare in front of it)
    terminates TLS and forwards plain HTTP. That header is only trustworthy
    because every path into the instance goes through the sandbox proxy, which
    sets it — a container published straight to the internet would not qualify.
    """
    aliases = instance_aliases(inst_cfg)
    if not aliases:
        return []
    listed = ", ".join(_php_squote(a) for a in aliases)
    return [
        f"$sandbox_alias_hosts = array({listed});",
        "$sandbox_alias_host = isset($_SERVER['HTTP_HOST'])",
        "    ? rtrim(strtolower(trim((string) $_SERVER['HTTP_HOST'])), '.') : '';",
        "if (in_array($sandbox_alias_host, $sandbox_alias_hosts, true)) {",
        "    $sandbox_alias_scheme = 'http';",
        "    if (!empty($_SERVER['HTTPS'])",
        "        && strtolower((string) $_SERVER['HTTPS']) !== 'off') {",
        "        $sandbox_alias_scheme = 'https';",
        "    } elseif (isset($_SERVER['HTTP_X_FORWARDED_PROTO'])",
        "        && strtolower((string) $_SERVER['HTTP_X_FORWARDED_PROTO']) === 'https') {",
        "        $sandbox_alias_scheme = 'https';",
        "    }",
        "    $sandbox_alias_url = $sandbox_alias_scheme . '://' . $sandbox_alias_host;",
        "    defined('WP_HOME') || define('WP_HOME', $sandbox_alias_url);",
        "    defined('WP_SITEURL') || define('WP_SITEURL', $sandbox_alias_url);",
        "}",
    ]


def _env_config_lines(inst_cfg: dict, docroot: str = "/var/www/html",
                      indent: int = 6) -> str:
    """WORDPRESS_DEBUG + WORDPRESS_CONFIG_EXTRA env entries for a compose
    service. Set on BOTH the web tier and wpcli so `wp eval`/tests see the
    same constants the site runs with (the generated wp-config.php reads both
    from the env of whichever container is executing)."""
    pad = " " * indent
    # Compose interpolates $vars inside the YAML — a PHP `$base` would warn
    # "variable is not set" and land as an empty string. `$$` escapes it.
    php = _config_extra_php(inst_cfg, docroot).replace("$", "$$")
    body = "\n".join(f"{pad}  {ln}" for ln in php.splitlines())
    return (f"{pad}WORDPRESS_DEBUG: \"{_wp_debug_env(inst_cfg)}\"\n"
            f"{pad}WORDPRESS_CONFIG_EXTRA: |\n{body}")


# Per-process result of the Linux gateway lookup: {"hosts": [...], "at": t}.
# A found gateway is kept for the process; a miss is kept for
# _GATEWAY_MISS_TTL seconds, so `write_compose_files` (which renders every
# instance on most commands) asks the engine once, while a long-running MCP
# server still picks the gateway up once the engine is ready.
_PUBLISH_GATEWAY_CACHE: dict = {}
_GATEWAY_MISS_TTL = 60.0
_DOCKER_DEFAULT_BRIDGE = "docker0"


def _host_address_is_local(address: str) -> bool:
    """True when this host owns `address` (a socket can bind to it).

    Docker refuses to publish on an address the host does not have, which
    would fail the whole `compose up`. Rootless engines and VM-backed
    engines keep their bridge gateway inside another network namespace, so
    the address is checked here instead of assumed."""
    import socket
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind((address, 0))
        return True
    except OSError:
        return False


def _default_bridge_facts() -> tuple[str, str] | None:
    """(gateway, host interface) of Docker's default `bridge` network, or None.

    One bounded `docker network inspect`; the gateway must be a private IPv4
    address, as for the `sb web` bridge (`_bridge_hosts`)."""
    import ipaddress
    try:
        result = subprocess.run(
            ["docker", "network", "inspect", "bridge", "--format",
             '{{range .IPAM.Config}}{{.Gateway}},{{end}} '
             '{{index .Options "com.docker.network.bridge.name"}}'],
            capture_output=True, text=True, timeout=5, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    parts = (result.stdout or "").split()
    if not parts:
        return None
    # One gateway per IPAM entry; a dual-stack bridge also lists an IPv6 one.
    gateway = None
    for candidate in parts[0].split(","):
        try:
            gateway = ipaddress.IPv4Address(candidate)
            break
        except ValueError:
            continue
    if gateway is None:
        return None
    private = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
    if not any(gateway in ipaddress.ip_network(net) for net in private):
        return None
    return str(gateway), (parts[1] if len(parts) > 1 else "")


def _gateway_miss(reason: str) -> list[str]:
    print(f"note: instance ports are published on 127.0.0.1 only: {reason}. "
          "host.docker.internal from a container (clean-URL proxy, sb ci) cannot "
          "reach them; see docs/sandbox-config-reference.md \"Network exposure\".",
          file=sys.stderr)
    return []


def _lookup_gateway() -> list[str]:
    facts = _default_bridge_facts()
    if facts is None:
        return _gateway_miss("the Docker bridge gateway could not be read")
    gateway, bridge = facts
    if bridge != _DOCKER_DEFAULT_BRIDGE:
        # dockerd `"bridge": "<existing bridge>"` reuses a host bridge that
        # usually carries the LAN address; publishing there would be the LAN.
        return _gateway_miss(f"the default bridge network uses {bridge or 'an unnamed interface'}, "
                             f"not {_DOCKER_DEFAULT_BRIDGE}")
    if not _host_address_is_local(gateway):
        return _gateway_miss(f"this host does not own the gateway {gateway} "
                             "(rootless or VM-backed engine)")
    return [gateway]


def _loopback_publish_hosts() -> list[str]:
    """Host addresses an instance's ports are published on by default.

    Always 127.0.0.1. On Linux, also the gateway of Docker's own `docker0`
    bridge, which is what `host.docker.internal` (`host-gateway`) resolves to
    there by default: the clean-URL Caddy proxy, `sb ci` job containers and
    the loopback mu-plugin fallback reach an instance through that name. In a
    default Docker setup that address is not reachable from the LAN. A
    gateway on another bridge (dockerd `"bridge": ...`) or one this host does
    not own is left out, with one stderr line. Docker Desktop and OrbStack
    forward `host.docker.internal` to the host's loopback, so 127.0.0.1 is
    enough there. A remote-only controller never asks the engine."""
    import time
    hosts = ["127.0.0.1"]
    if not sys.platform.startswith("linux") or local_runtime_remote_only():
        return hosts
    cached = _PUBLISH_GATEWAY_CACHE.get("hosts")
    fresh = cached is not None and (
        cached or time.monotonic() - _PUBLISH_GATEWAY_CACHE.get("at", 0.0) < _GATEWAY_MISS_TTL)
    if not fresh:
        cached = _lookup_gateway()
        _PUBLISH_GATEWAY_CACHE.update(hosts=cached, at=time.monotonic())
    return hosts + [host for host in cached if host not in hosts]


def announce_port_binding(instance: str, inst_cfg: dict) -> None:
    """One stderr line when an instance is started or recreated on every
    interface, so a committed opt-in never goes unnoticed in a clone."""
    if instance_exposed_to_network(inst_cfg):
        print(f"note: {instance}: ports are published on every network interface "
              "(exposeToNetwork: true); other machines on the network can reach "
              "this site, its database and Mailpit.", file=sys.stderr)


def instance_exposed_to_network(inst_cfg: dict) -> bool:
    """True when the instance opted in to publishing on every interface."""
    return inst_cfg.get("expose_to_network") is True


def publish_hosts(inst_cfg: dict) -> list[str]:
    """Host addresses for this instance's published ports. An empty string
    means no address, i.e. every interface (the `exposeToNetwork` opt-in)."""
    if instance_exposed_to_network(inst_cfg):
        return [""]
    return _loopback_publish_hosts()


def _port_lines(inst_cfg: dict, mappings: list[tuple[object, object]],
                indent: int = 6, *, gateway: bool = False) -> str:
    """Compose `ports:` entries for (host_port, container_port) pairs.

    By default each pair is published on loopback (plus the Linux Docker
    gateway, see `_loopback_publish_hosts`), never on the LAN. With the
    `exposeToNetwork` opt-in the lines are the historical address-less
    form, which Docker publishes on every interface. An empty host port keeps
    Docker's random host port (`"127.0.0.1::1025"`).

    Only the web port, which containers reach as `host.docker.internal`,
    passes ``gateway=True``. The database, Mailpit and the OLS console stay
    on 127.0.0.1: a LAN host that routes to the gateway address could reach
    anything published there."""
    pad = " " * indent
    lines = []
    hosts = publish_hosts(inst_cfg)
    if not gateway:
        hosts = [host for host in hosts if host in ("", "127.0.0.1")]
    for host_ip in hosts:
        for host_port, container_port in mappings:
            if host_ip:
                spec = f"{host_ip}:{host_port}:{container_port}"
            elif host_port:
                spec = f"{host_port}:{container_port}"
            else:
                spec = f"{container_port}"
            lines.append(f'{pad}- "{spec}"')
    return "\n".join(lines)


def _web_apache(instance: str, inst_cfg: dict, plugins_host: Path) -> str:
    """The original single-service Apache + mod_php web tier (default).
    Kept byte-identical to the pre-multi-server template, apart from the
    published port's host address (loopback unless `exposeToNetwork`)."""
    image = _instance_web_image("apache", inst_cfg)
    return f"""  wp:
    image: {image}
    # Reach the host `sb web` snapshot bridge from in-container PHP
    # (auto on Docker Desktop; explicit for Linux/Docker Engine).
    extra_hosts:
      - "host.docker.internal:host-gateway"
    depends_on:
      db:
        condition: service_healthy
    ports:
{_port_lines(inst_cfg, [(inst_cfg["wordpress_port"], 80)], gateway=True)}
    # The official wordpress:latest image ships Apache with
    # `AllowOverride None` for /var/www/, which silently breaks pretty
    # permalinks (wp-json/ 404s). Patch the conf on every start, then
    # hand off to the image's entrypoint.
    #
    # Permissions reconciler: on this bind mount wp-content/upgrade and
    # wp-content/uploads can end up owned by root, which the Apache worker
    # (www-data) cannot write — so WordPress plugin/theme installs (and FSI)
    # fail with "Directory listing failed." / "Destination folder already
    # exists." Once WP core is copied, a short background loop keeps those
    # dirs owned by www-data through the provisioning window; once set they
    # persist for the session (WP reuses the upgrade dir across installs).
    command: >
      bash -c "sed -i 's|AllowOverride None|AllowOverride All|g' /etc/apache2/apache2.conf
      ; ( while [ ! -f /var/www/html/wp-load.php ]; do sleep 1; done
      ; for i in 1 2 3 4 5 6 7 8 9 10 11 12; do mkdir -p /var/www/html/wp-content/plugins /var/www/html/wp-content/upgrade /var/www/html/wp-content/upgrade-temp-backup ; chown www-data:www-data /var/www/html/wp-content 2>/dev/null || true ; chmod 0777 /var/www/html/wp-content /var/www/html/wp-content/plugins /var/www/html/wp-content/upgrade /var/www/html/wp-content/upgrade-temp-backup /var/www/html/wp-content/uploads 2>/dev/null || true ; chown -R www-data:www-data /var/www/html/wp-content/plugins /var/www/html/wp-content/upgrade /var/www/html/wp-content/upgrade-temp-backup /var/www/html/wp-content/uploads 2>/dev/null || true ; sleep 4 ; done ) &
      docker-entrypoint.sh apache2-foreground"
    environment:
      WORDPRESS_DB_HOST: db:3306
      WORDPRESS_DB_USER: wp
      WORDPRESS_DB_PASSWORD: wp
      WORDPRESS_DB_NAME: wp
      # wp-cli runs here via `exec -u www-data` (HOME=/var/www, unwritable) — point
      # its download cache at a writable path so it doesn't warn on every call.
      WP_CLI_CACHE_DIR: /tmp/.wp-cli/cache
{_env_config_lines(inst_cfg)}
    volumes:
      - {RUNTIME_DIR}/wp-{instance}:/var/www/html
      - {RUNTIME_DIR}/seeds:/seeds
      # Shared plugin/theme download cache: the dl-cache mu-plugin serves &
      # populates zips here so WP-runtime installs (Templately FSI especially)
      # reuse a cached zip instead of re-downloading. Shared across instances.
      - {RUNTIME_DIR}/dl-cache/wp-http:/sandbox-dl-cache
      # Bind-mount plugin sources at the same absolute host path so the
      # symlinks ensure_instance creates under wp-content/plugins/ resolve
      # inside the container.
      - {plugins_host}:{plugins_host}:ro{_extra_vol_lines(inst_cfg)}
      - {ROOT}/config/php-sandbox.ini:/usr/local/etc/php/conf.d/zz-sandbox.ini:ro
      # Built-in wp-cli: shared host phar → exec `wp` in this container (no per-call container).
      - {RUNTIME_DIR}/bin/wp-cli.phar:/usr/local/bin/wp:ro
"""


def _web_nginx(instance: str, inst_cfg: dict, plugins_host: Path) -> str:
    """nginx + php-fpm: two services sharing the WP bind-mount at the SAME
    path (/var/www/html). The `wp` service is php-fpm (internal :9000, no
    published port); `nginx` publishes the instance's wordpress_port and
    reverse-proxies .php to wp:9000. nginx-sandbox.conf carries the WP
    front-controller rewrite (permalinks + /wp-json/ both fall through to
    index.php). Default image is Apache-specific, so pin the fpm flavor here."""
    fpm_image = _instance_web_image("nginx", inst_cfg)
    return f"""  wp:
    image: {fpm_image}
    extra_hosts:                       # reach the host `sb web` snapshot bridge
      - "host.docker.internal:host-gateway"
    depends_on:
      db:
        condition: service_healthy
    # The WordPress bind mount can leave wp-content/plugins owned by the host
    # user, while PHP-FPM runs as www-data. Reconcile the install destination
    # during bootstrap so wp.org and wp-admin plugin installs can create a slug
    # directory (the Apache variant uses the same repair loop).
    command: >
      bash -c "( while [ ! -f /var/www/html/wp-load.php ]; do sleep 1; done
      ; for i in 1 2 3 4 5 6 7 8 9 10 11 12; do mkdir -p /var/www/html/wp-content/plugins /var/www/html/wp-content/upgrade /var/www/html/wp-content/upgrade-temp-backup ; chown www-data:www-data /var/www/html/wp-content 2>/dev/null || true ; chmod 0777 /var/www/html/wp-content /var/www/html/wp-content/plugins /var/www/html/wp-content/upgrade /var/www/html/wp-content/upgrade-temp-backup /var/www/html/wp-content/uploads 2>/dev/null || true ; chown -R www-data:www-data /var/www/html/wp-content/plugins /var/www/html/wp-content/upgrade /var/www/html/wp-content/upgrade-temp-backup /var/www/html/wp-content/uploads 2>/dev/null || true ; sleep 4 ; done ) &
      docker-entrypoint.sh php-fpm"
    # php-fpm listens on :9000 internally; nginx reaches it as wp:9000.
    # No published port — only nginx is web-facing.
    environment:
      WORDPRESS_DB_HOST: db:3306
      WORDPRESS_DB_USER: wp
      WORDPRESS_DB_PASSWORD: wp
      WORDPRESS_DB_NAME: wp
      # wp-cli runs here via `exec -u www-data` (HOME=/var/www, unwritable) — point
      # its download cache at a writable path so it doesn't warn on every call.
      WP_CLI_CACHE_DIR: /tmp/.wp-cli/cache
{_env_config_lines(inst_cfg)}
    volumes:
      - {RUNTIME_DIR}/wp-{instance}:/var/www/html
      - {RUNTIME_DIR}/seeds:/seeds
      - {plugins_host}:{plugins_host}:ro{_extra_vol_lines(inst_cfg)}
      - {RUNTIME_DIR}/dl-cache/wp-http:/sandbox-dl-cache
      - {ROOT}/config/php-sandbox.ini:/usr/local/etc/php/conf.d/zz-sandbox.ini:ro
      - {ROOT}/config/fpm-sandbox.conf:/usr/local/etc/php-fpm.d/zz-sandbox.conf:ro
      # Built-in wp-cli: shared host phar → exec `wp` in the fpm container.
      - {RUNTIME_DIR}/bin/wp-cli.phar:/usr/local/bin/wp:ro

  nginx:
    image: nginx:1.27-alpine
    depends_on:
      - wp
    ports:
{_port_lines(inst_cfg, [(inst_cfg["wordpress_port"], 80)], gateway=True)}
    volumes:
      # Same WP files nginx serves statically + computes $document_root from.
      - {RUNTIME_DIR}/wp-{instance}:/var/www/html:ro
      # Plugins are symlinked into wp-content/plugins as ABSOLUTE host paths
      # under plugins_host. nginx serves their static assets (js/css/images)
      # itself, so it must resolve those symlinks too — mount plugins_host at
      # the same path it does in the fpm `wp` service, or every symlinked
      # plugin's assets 404 and its admin UI renders blank.
      - {plugins_host}:{plugins_host}:ro{_extra_vol_lines(inst_cfg, ro=True)}
      - {ROOT}/config/nginx-sandbox.conf:/etc/nginx/conf.d/default.conf:ro{_server_config_nginx_mount(inst_cfg)}
"""


def _server_config_nginx_mount(inst_cfg: dict) -> str:
    incarnation = inst_cfg.get("instance_incarnation_id")
    if not incarnation:
        return ""
    try:
        base_dir = Path(RUNTIME_DIR) / "server-config"
        base_dir.mkdir(parents=True, exist_ok=True)
        base_dir.chmod(0o700)
        inc_dir = base_dir / incarnation
        inc_dir.mkdir(parents=True, exist_ok=True)
        inc_dir.chmod(0o700)
    except OSError:
        pass
    return f"\n      - {RUNTIME_DIR}/server-config/{incarnation}:/etc/nginx/sandbox-fragments:ro"


def _web_litespeed(instance: str, inst_cfg: dict, plugins_host: Path) -> str:
    """OpenLiteSpeed: a single container — lsphp runs in-process via LSAPI,
    so there's no separate fpm service. Different docroot
    (/var/www/vhosts/localhost/html) and uid (1000). The image's `docker`
    vhost template already does `autoLoadHtaccess`, so no custom OLS config is
    mounted — instead cmd_install writes the WP .htaccess into the docroot
    (WP itself won't, under OLS). That drives permalinks + REST."""
    rt = _server_runtime("litespeed")
    docroot = rt["docroot"]
    ls_image = _web_image("litespeed", inst_cfg.get("php_version"),
                          inst_cfg.get("wp_version"), inst_cfg.get("wordpress_image"))
    return f"""  wp:
    image: {ls_image}
    extra_hosts:                       # reach the host `sb web` snapshot bridge
      - "host.docker.internal:host-gateway"
    depends_on:
      db:
        condition: service_healthy
    # Second pair: the OLS WebAdmin console.
    ports:
{_port_lines(inst_cfg, [(inst_cfg["wordpress_port"], 80)], gateway=True)}
{_port_lines(inst_cfg, [(inst_cfg["wordpress_port"] + 1000, 7080)])}
    environment:
      TZ: UTC
      # wp-cli runs here via `exec -u www-data` (HOME=/var/www, unwritable) — point
      # its download cache at a writable path so it doesn't warn on every call.
      WP_CLI_CACHE_DIR: /tmp/.wp-cli/cache
    volumes:
      - {RUNTIME_DIR}/wp-{instance}:{docroot}
      - {RUNTIME_DIR}/seeds:/seeds
      - {plugins_host}:{plugins_host}:ro{_extra_vol_lines(inst_cfg)}
      - {RUNTIME_DIR}/dl-cache/wp-http:/sandbox-dl-cache{_server_config_ols_mount(inst_cfg)}
"""


def _server_config_ols_mount(inst_cfg: dict) -> str:
    incarnation = inst_cfg.get("instance_incarnation_id")
    if not incarnation:
        return ""
    try:
        base_dir = Path(RUNTIME_DIR) / "server-config"
        base_dir.mkdir(parents=True, exist_ok=True)
        base_dir.chmod(0o700)
        inc_dir = base_dir / incarnation
        inc_dir.mkdir(parents=True, exist_ok=True)
        inc_dir.chmod(0o700)
    except OSError:
        pass
    return f"\n      - {RUNTIME_DIR}/server-config/{incarnation}:/usr/local/lsws/conf/vhosts-include:ro"



def _wpcli_service(instance: str, inst_cfg: dict, plugins_host: Path) -> str:
    """The wp-cli helper container. Must mount the SAME host WP dir at the
    SAME in-container docroot as the web tier, and run as the matching uid,
    so `./sb wp` operates on the files the web server actually serves."""
    rt = _server_runtime(inst_cfg["server"])
    docroot = rt["docroot"]
    return f"""  wpcli:
    image: {_instance_wpcli_image(inst_cfg)}
    depends_on:
      - wp
    user: "{rt["uid"]}"
    working_dir: {docroot}
    environment:
      WORDPRESS_DB_HOST: db:3306
      WORDPRESS_DB_USER: wp
      WORDPRESS_DB_PASSWORD: wp
      WORDPRESS_DB_NAME: wp
      HOME: /tmp
      PAGER: cat
      WP_CLI_CACHE_DIR: /tmp/.wp-cli/cache
{_env_config_lines(inst_cfg, docroot)}
    volumes:
      - {RUNTIME_DIR}/wp-{instance}:{docroot}
      - {RUNTIME_DIR}/seeds:/seeds
      - {plugins_host}:{plugins_host}:ro{_extra_vol_lines(inst_cfg)}
      # Persistent, shared wp-cli download cache (WP_CLI_CACHE_DIR points here):
      # `wp plugin/theme/core install` reuse downloads across instances + runs
      # instead of re-fetching into ephemeral /tmp every time.
      - {RUNTIME_DIR}/dl-cache/wp-cli:/tmp/.wp-cli/cache
      - {ROOT}/config/php-sandbox.ini:/usr/local/etc/php/conf.d/zz-sandbox.ini:ro
    entrypoint: ["wp", "--allow-root"]
    command: ["--info"]
"""


_WEB_BUILDERS = {
    "apache": _web_apache,
    "nginx": _web_nginx,
    "litespeed": _web_litespeed,
}


def render_compose(instance: str, inst_cfg: dict, plugins_host: Path) -> str:
    """Build the docker-compose YAML for one instance.

    The db + mailpit + wpcli tiers are shared; only the web tier (the `wp`
    service, plus an `nginx` sidecar for the nginx server) is chosen by
    inst_cfg["server"]. Kept as Python f-strings (no Jinja2 dependency) —
    the templates are small and stable enough to inline.
    """
    server = inst_cfg.get("server", "nginx")
    web = _WEB_BUILDERS[server](instance, inst_cfg, plugins_host)
    wpcli_svc = _wpcli_service(instance, inst_cfg, plugins_host)
    return f"""# Generated by ./sb — do not edit by hand. Edit sandbox.yml + re-run ./sb apply.
# server: {server}
name: {project_name(instance)}

services:
{web}
  db:
    image: {inst_cfg["mariadb_image"]}
    environment:
      MARIADB_DATABASE: wp
      MARIADB_USER: wp
      MARIADB_PASSWORD: wp
      MARIADB_ROOT_PASSWORD: root
    ports:
{_port_lines(inst_cfg, [(inst_cfg["db_port"], 3306)])}
    volumes:
      - db_data:/var/lib/mysql
    healthcheck:
      test: ["CMD-SHELL", "mariadb-admin --user=root --password=$$MARIADB_ROOT_PASSWORD ping --silent"]
      interval: 5s
      retries: 20

  mailpit:
    image: axllent/mailpit
    # 8025 is the web inbox. 1025 (SMTP) gets a random host port; WordPress
    # sends to mailpit:1025 over the Compose network, not through it.
    ports:
{_port_lines(inst_cfg, [(inst_cfg["mailpit_port"], 8025), ("", 1025)])}

{wpcli_svc}
volumes:
  db_data:
"""


# The shared download cache's layers, in display order. wp-cli holds wp-cli's
# own versioned cache (plugin/theme/core installs); wp-http holds the runtime
# HTTP cache the dl-cache mu-plugin populates (Templately FSI etc.).
_DL_CACHE_LAYERS = {
    "wp-cli": "wp-cli install cache (plugins/themes/core)",
    "wp-http": "WP runtime cache (Templately FSI etc.)",
}


def _human_bytes(n: int) -> str:
    """Compact human-readable size, e.g. 1.4 MB."""
    f = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if f < 1024 or unit == "TB":
            return f"{f:.0f} {unit}" if unit == "B" else f"{f:.1f} {unit}"
        f /= 1024
    return f"{n} B"


def dl_cache_info() -> dict:
    """File count + byte size of the shared download cache, per layer. Pure
    read — used by `./sb cache` and the MCP cache_info tool."""
    layers = []
    for sub, label in _DL_CACHE_LAYERS.items():
        d = DL_CACHE_DIR / sub
        files = [f for f in d.rglob("*") if f.is_file()] if d.is_dir() else []
        layers.append({
            "name": sub, "label": label, "path": str(d),
            "files": len(files),
            "bytes": sum(f.stat().st_size for f in files),
        })
    return {
        "dir": str(DL_CACHE_DIR),
        "layers": layers,
        "total_files": sum(l["files"] for l in layers),
        "total_bytes": sum(l["bytes"] for l in layers),
    }


def dl_cache_clear(layer: str | None = None) -> dict:
    """Empty the shared download cache (optionally a single layer: wp-cli |
    wp-http). Re-creates the now-empty dirs 0777 so the next compose run finds
    them ready to bind-mount. Returns the freed byte count."""
    if layer and layer not in _DL_CACHE_LAYERS:
        raise ValueError(f"unknown cache layer '{layer}' "
                         f"(expected one of {', '.join(_DL_CACHE_LAYERS)})")
    subs = [layer] if layer else list(_DL_CACHE_LAYERS)
    freed = 0
    for sub in subs:
        d = DL_CACHE_DIR / sub
        if d.is_dir():
            freed += sum(f.stat().st_size for f in d.rglob("*") if f.is_file())
            shutil.rmtree(d, ignore_errors=True)
        d.mkdir(parents=True, exist_ok=True)
        try:
            d.chmod(0o777)
        except OSError:
            pass
    return {"cleared": subs, "freed_bytes": freed}


def write_compose_files(cfg: dict) -> None:
    """Regenerate one compose file per instance under runtime/compose/.

    Idempotent: safe to call on every `sb` invocation. Old compose files
    for instances no longer in sandbox.yml are removed so stale stacks
    don't linger.
    """
    COMPOSE_DIR.mkdir(parents=True, exist_ok=True)
    _ensure_wp_cli_phar()  # shared wp-cli phar mounted into each wp container (built-in wp-cli)
    _sync_shipped_seeds()  # seed fixtures shipped in the repo → base SEEDS_DIR (spec 009)
    # Shared, persistent download caches bind-mounted into every instance's web
    # + wpcli tiers. Pre-create them 0777 so the bind mount isn't created
    # root-owned by Docker (the container uids — www-data 33 / lsphp 1000 —
    # must be able to write cached zips).
    for sub in _DL_CACHE_LAYERS:
        d = DL_CACHE_DIR / sub
        d.mkdir(parents=True, exist_ok=True)
        try:
            d.chmod(0o777)
        except OSError:
            pass
    plugins_host = _plugins_home(cfg)
    instances = resolve_instances(cfg)

    # Write current instances. herd (host) instances have no docker stack —
    # no compose file (the orphan sweep below also removes a stale one left
    # over from a docker→herd re-provision).
    current_files = set()
    for name, inst_cfg in instances.items():
        if inst_cfg.get("server") == "herd":
            continue
        path = compose_file(name)
        path.write_text(render_compose(name, inst_cfg, plugins_host))
        current_files.add(path.name)

    # Remove orphaned compose files (instance was deleted from sandbox.yml).
    # Only remove .yml under our managed dir — don't touch user files.
    for existing in COMPOSE_DIR.glob("*.yml"):
        if existing.name not in current_files:
            # A parallel CLI invocation may have removed this same orphan
            # after the directory scan completed.
            existing.unlink(missing_ok=True)


def local_runtime_selection():
    """Effective machine local-runtime mode (spec 082): `docker` or `none`.

    Precedence: SANDBOX_LOCAL_RUNTIME, then `controller.local_runtime` in
    sandbox.local.yml, then `docker`. An unknown value raises
    LocalRuntimeConfigError rather than silently meaning Docker.
    """
    from sandbox.config.local_runtime import resolve_local_runtime
    machine: Mapping = {}
    try:
        import yaml  # noqa: F401
    except ImportError:
        pass
    else:
        machine = _local_yaml() or {}
    return resolve_local_runtime(env=os.environ, machine=machine)


def local_runtime_remote_only() -> bool:
    """True when this controller must not reach a local container engine.

    For observational callers (inventory, proxy probes): a malformed switch
    also counts, so a typo never turns into an engine call. Effectful callers
    use `_require_local_docker_runtime`, which reports the error instead.
    """
    from sandbox.config.local_runtime import LocalRuntimeConfigError
    try:
        return local_runtime_selection().remote_only
    except LocalRuntimeConfigError:
        return True


def _require_local_docker_runtime() -> None:
    """Refuse before any engine call on a remote-only controller."""
    from sandbox.config.local_runtime import (
        LocalRuntimeConfigError, remote_only_message,
    )
    try:
        selection = local_runtime_selection()
    except LocalRuntimeConfigError as exc:
        die(str(exc))
    if selection.remote_only:
        die(remote_only_message(selection))


def compose(*args: str, instance: str,
            check: bool = True, capture: bool = False,
            timeout: float | None = None, stdin=None, stdout=None, runner=None):
    """Run `docker compose` against one instance's stack.

    Uses the per-instance project name (-p sandbox-<instance>) and
    generated compose file. Caller must have run write_compose_files()
    at least once (the CLI entrypoint does this on every invocation).
    Refuses on a remote-only controller (spec 082) before running Docker.
    ``runner`` (a ``BoundedProcessRunner.run``) replaces the buffered run for
    callers that need bounded streams and a timeout result with partial
    output; it is called as ``runner(argv, cwd=ROOT, timeout=timeout)``.
    """
    _require_local_docker_runtime()
    if shutil.which("docker") is None:
        # Answer a missing engine here, where it first goes wrong, instead of
        # letting every caller meet a FileNotFoundError traceback (spec 082).
        message = ("Docker CLI is not installed or is not on PATH; install "
                   "Docker Desktop/OrbStack, or set controller.local_runtime: "
                   "none in sandbox.local.yml for a remote-only controller.")
        if check:
            die(message)
        return subprocess.CompletedProcess(
            ["docker", "compose", *args], 127, stdout="", stderr=message)
    run_kwargs = {
        "check": check,
        "capture": capture,
        "timeout": timeout,
    }
    if stdin is not None:
        run_kwargs["stdin"] = stdin
    if stdout is not None:
        run_kwargs["stdout"] = stdout
    invoke = run
    if runner is not None:
        if check or capture or stdin is not None or stdout is not None:
            raise ValueError("compose runner owns capture; pass check=False only")

        def invoke(argv, **_kwargs):
            return runner(argv, cwd=str(ROOT), timeout=timeout)
    # Spec 063: on a host with development ranges, allocate the stack's
    # networks before any subcommand that can create them (`up`, `create`,
    # and the `run --rm wpcli` fallback) and pass the subnet override last; a
    # volume-removing `down` frees them. Inert when the host has no ranges.
    from sandbox.remote_network import runtime as range_runtime
    ranges = range_runtime.default_runtime(compose_config=_compose_config,
                                           workspace_of=_range_workspace)
    if ranges is None:
        return invoke([*_compose_base(instance), "--project-directory", str(ROOT), *args],
                      **run_kwargs)
    removes = args[:1] == ("down",) and ("-v" in args or "--volumes" in args)
    creates = args[:1] in _RANGE_CREATES
    # Only creators and a volume-removing down take the lock, so a long
    # `logs -f` or `exec` never holds up a teardown.
    with (ranges.lifecycle(instance, exclusive=removes) if creates or removes
          else contextlib.nullcontext()):
        if creates:
            refusal = _prepare_ranges(ranges, instance)
            if refusal is not None:
                # check=False callers (apply, `up`) treat this like a failed
                # Compose run, so their rollback and typed reporting apply.
                if check:
                    die(refusal)
                return subprocess.CompletedProcess(list(args), 1, stdout="", stderr=refusal)
        result = invoke(
            [*_compose_base(instance), *ranges.compose_args(instance),
             # Resolve the compose file's relative paths (./config, ./runtime)
             # against the sandbox ROOT, not the compose file's own dir
             # (runtime/compose/). Without this, `./config/x` would resolve to
             # runtime/compose/config/x. Load-bearing for the nginx/litespeed
             # server config mounts.
             "--project-directory", str(ROOT),
             *args],
            **run_kwargs,
        )
        if removes and (check or getattr(result, "returncode", 0) == 0):
            ranges.release(instance)
        elif creates and getattr(result, "returncode", 0) not in (0, None):
            result = _typed_collision(result)
    return result


# A WordPress exec job's one-off container carries both labels; ownership is
# the binding label, never the container name (sandbox/jobs/exec_cessation.py).
EXEC_LABEL_JOB = "sandbox.job"
EXEC_LABEL_BINDING = "sandbox.job.binding"
EXEC_SERVICE = "exec"
_EXEC_BINDING = re.compile(r"[0-9a-f]{32}")
_EXEC_CONTAINER_ID = re.compile(r"[0-9a-f]{64}")
# Docker keeps at most this much of a one-off container's log on disk.
EXEC_LOG_OPTIONS = {"max-size": "1m", "max-file": "1"}
# Ambient settings that would redirect an exec call to another engine or
# widen what Compose does (orphan removal, other files or profiles).
_EXEC_CLEARED_ENVIRONMENT = frozenset({
    "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH",
    "COMPOSE_FILE", "COMPOSE_PROJECT_NAME", "COMPOSE_PROFILES", "COMPOSE_REMOVE_ORPHANS",
    "COMPOSE_ENV_FILES", "COMPOSE_PATH_SEPARATOR"})
# Compose starts only after the job records the launcher's PID: the wrapper
# waits for "go" on stdin and exits without running Compose on anything else.
_EXEC_GATE = 'IFS= read -r go || exit 125; [ "$go" = go ] || exit 125; exec "$@" </dev/null'
# Keys of the wp service a one-off copy drops, as `compose run` does.
_EXEC_DROPPED_KEYS = (
    "ports", "depends_on", "healthcheck", "container_name", "restart", "build", "links",
    "expose", "profiles", "deploy", "develop", "scale", "labels", "label_file", "logging",
    "tty", "stdin_open", "pull_policy", "extends", "hostname", "domainname", "mac_address")


class ExecDaemonUnsupported(ValueError):
    """The Docker engine is not a local unix socket (wordpress_exec_daemon_unsupported)."""


def _socket_identity(path: str) -> str | None:
    """The socket file's device, inode and change time.

    Linux reuses a freed inode number at once, so a socket recreated at the
    same path can keep it; its change time still differs.
    """
    import stat as stat_module
    try:
        info = os.stat(path)
    except OSError:
        return None
    return (f"{info.st_dev}:{info.st_ino}:{info.st_ctime_ns}"
            if stat_module.S_ISSOCK(info.st_mode) else None)


def _exec_environment(binding: dict) -> dict | None:
    """The environment for every exec call: the recorded endpoint as DOCKER_HOST, nothing that redirects it."""
    endpoint = binding.get("endpoint")
    if not isinstance(endpoint, str) or not endpoint.startswith("unix://"):
        return None
    environment = {key: value for key, value in os.environ.items()
                   if key not in _EXEC_CLEARED_ENVIRONMENT}
    environment["DOCKER_HOST"] = endpoint
    return environment


def exec_docker(binding: dict, *args: str, socket: str, timeout: float = 15.0,
                cancellation=None, max_output: int = 65_536):
    """One bounded docker CLI call on the recorded endpoint while its socket is ``socket``.

    The socket identity is checked right before the call and again after it;
    None means the call was not made or its answer cannot be attributed (the
    Docker CLI is missing, or the socket changed). Refuses on a remote-only
    controller like every other local engine call.
    """
    _require_local_docker_runtime()
    environment = _exec_environment(binding)
    path = str(binding.get("socket"))
    if shutil.which("docker") is None or environment is None or _socket_identity(path) != socket:
        return None
    from sandbox.services import BoundedProcessRunner
    result = BoundedProcessRunner(max_output=max_output).run(
        ["docker", *args], cwd=str(ROOT), env=environment, timeout=timeout,
        cancellation=cancellation, start_new_session=False)
    return result if _socket_identity(path) == socket else None


def _exec_ok(result) -> bool:
    return (result is not None and result.returncode == 0
            and result.termination_reason is None)


def exec_socket(binding: dict, *, strict: bool) -> str | None:
    """The socket identity for one check, once ``docker info`` on it names the recorded daemon.

    ``strict`` (a launch): the socket must be the recorded one. Otherwise a
    socket replaced at the recorded path counts when the same daemon answers
    on it, as after an engine restart. Calls made with the returned identity
    are refused if the socket changes again. None when neither holds.
    """
    socket = _socket_identity(str(binding.get("socket")))
    if socket is None or (strict and socket != binding.get("socket_id")):
        return None
    info = exec_docker(binding, "info", "--format", "{{.ID}}", socket=socket)
    if not _exec_ok(info) or info.stdout.strip() != binding.get("daemon_id"):
        return None
    return socket


def _ambient_run(*args: str, timeout: float = 15.0):
    from sandbox.services import BoundedProcessRunner
    return BoundedProcessRunner(max_output=65_536).run(
        ["docker", *args], cwd=str(ROOT), timeout=timeout, start_new_session=False)


def exec_daemon_identity() -> dict | None:
    """The engine this process's docker selects, pinned for a WordPress exec job.

    Only a local unix socket is supported: ``DOCKER_HOST=unix://...`` or a
    context whose endpoint is ``unix://`` and that carries no TLS material.
    A context is resolved here, once, to its literal endpoint; every later
    call uses that endpoint as DOCKER_HOST, so changing the context cannot
    redirect the job. Anything else raises ``ExecDaemonUnsupported``.
    Returns None when the engine cannot be identified.
    """
    _require_local_docker_runtime()
    if shutil.which("docker") is None:
        return None
    host = os.environ.get("DOCKER_HOST")
    context = None
    if host:
        endpoint, tls = host, bool(os.environ.get("DOCKER_TLS_VERIFY") or os.environ.get("DOCKER_CERT_PATH"))
    else:
        context = os.environ.get("DOCKER_CONTEXT")
        if not context:
            shown = _ambient_run("context", "show")
            context = shown.stdout.strip() if _exec_ok(shown) else ""
        if not context or len(context) > 256 or "\n" in context:
            return None
        inspected = _ambient_run("context", "inspect", context)
        try:
            described = json.loads(inspected.stdout)[0] if _exec_ok(inspected) else None
            docker = described["Endpoints"]["docker"]
            endpoint = docker.get("Host") or ""
            tls = bool(described.get("TLSMaterial") or docker.get("SkipTLSVerify"))
        except (ValueError, KeyError, IndexError, TypeError, AttributeError):
            return None
    if not endpoint.startswith("unix://") or tls:
        raise ExecDaemonUnsupported(
            "WordPress exec supports only a local Docker engine on a unix socket "
            f"(DOCKER_HOST or context endpoint unix://...); this engine is {endpoint.split('://')[0] or 'unknown'}"
            + (" with TLS" if tls else ""))
    socket = endpoint[len("unix://"):]
    socket_id = _socket_identity(socket)
    if not socket or socket_id is None:
        return None
    binding = {"endpoint": endpoint, "docker_context": context, "socket": socket,
               "socket_id": socket_id}
    info = exec_docker(binding, "info", "--format", "{{.ID}}", socket=socket_id)
    daemon = info.stdout.strip() if _exec_ok(info) else ""
    if not daemon or len(daemon) > 256 or "\n" in daemon:
        return None
    return {**binding, "daemon_id": daemon}


def exec_owned_containers(binding: dict, *, socket: str | None = None) -> list[str] | None:
    """Full IDs of the containers carrying this binding's label on the recorded daemon.

    None when that daemon cannot be reached at the recorded endpoint: an
    empty listing from another engine proves nothing. Without ``socket``
    the check opens its own (``exec_socket``, a replaced socket allowed).
    """
    nonce = binding.get("binding")
    if not isinstance(nonce, str) or not _EXEC_BINDING.fullmatch(nonce):
        return None
    socket = socket or exec_socket(binding, strict=False)
    if socket is None:
        return None
    listed = exec_docker(binding, "ps", "-aq", "--no-trunc", "--filter",
                         f"label={EXEC_LABEL_BINDING}={nonce}", socket=socket)
    if not _exec_ok(listed):
        return None
    return listed.stdout.split()


def _exec_label_of(binding: dict, container: str, socket: str) -> str | None:
    """The container's binding label, "" when it has none, None when it is gone.

    Raises RuntimeError when Docker cannot answer.
    """
    result = exec_docker(binding, "inspect", "--type", "container", "--format",
                         "{{index .Config.Labels \"%s\"}}" % EXEC_LABEL_BINDING, container,
                         socket=socket)
    if _exec_ok(result):
        return result.stdout.strip()
    if result is not None and result.termination_reason is None and "no such" in (
            result.stderr or "").lower():
        return None
    raise RuntimeError("docker inspect did not answer")


def exec_remove_owned(binding: dict, container_id: str | None) -> dict:
    """Remove the recorded (or adopted) container by ID, and prove it gone.

    Runs on the recorded daemon only (``exec_socket``). Only the recorded ID
    is removed, and only while it carries this binding's label; any other
    container with the label is reported, never removed. ``removed_verified``
    is true only when the recorded ID no longer exists and a follow-up
    listing on that daemon is empty.
    """
    unavailable = {"removed_verified": False, "removed": [],
                   "detail": "the recorded Docker engine is unavailable or changed"}
    if container_id is None:
        return {**unavailable, "detail": "no container ID is recorded; nothing is removed"}
    if not _EXEC_CONTAINER_ID.fullmatch(str(container_id)):
        return {**unavailable, "detail": "the recorded container ID is invalid"}
    socket = exec_socket(binding, strict=False)
    if socket is None:
        return unavailable
    removed = []
    try:
        label = _exec_label_of(binding, container_id, socket)
        if label is not None:
            if label != binding["binding"]:
                return {**unavailable, "detail": "the recorded container does not carry this job's label"}
            exec_docker(binding, "rm", "-f", container_id, socket=socket, timeout=30)
            removed.append(container_id)
        gone = _exec_label_of(binding, container_id, socket) is None
    except RuntimeError:
        return {**unavailable, "removed": removed, "detail": "docker inspect did not answer"}
    check = exec_label_clear(binding)
    verified = gone and check["removed_verified"]
    return {"removed_verified": verified, "removed": removed,
            "detail": None if verified else (
                "the recorded container still exists" if not gone else check["detail"])}


def exec_label_clear(binding: dict) -> dict:
    """Whether no container carries this binding's label on the recorded daemon; removes nothing."""
    listed = exec_owned_containers(binding)
    if listed is None:
        return {"removed_verified": False, "removed": [],
                "detail": "the recorded Docker engine is unavailable or changed"}
    if listed:
        return {"removed_verified": False, "removed": [], "unaccounted": listed,
                "detail": f"{len(listed)} container(s) carry this job's label without a recorded ID: "
                          + ", ".join(item[:12] for item in listed)}
    return {"removed_verified": True, "removed": [], "detail": None}


def exec_compose(binding: dict, instance: str, project: str, path, *args: str,
                 timeout: float, cancellation=None, on_spawn=None, private: bool = False,
                 deadline: float | None = None, ready=None):
    """``docker compose`` on a job's own exec project and generated file.

    The project (``sandbox-exec-<job>``) is not the stack's, so the stack's
    ``up --remove-orphans`` never sees the exec container and an exec create
    never removes the stack's orphans. Runs on the recorded endpoint with the
    recorded socket, checked right before the launch and after it, inside the
    range lock (None when it changed). The project's dotenv is not read
    (``--env-file /dev/null``), so no ``COMPOSE_*`` setting comes back through
    it. A creating command holds the stack's range lifecycle lock like any
    other creator; the generated file attaches the stack's networks as
    external, so it takes no range override. With ``on_spawn``, Compose starts
    only on "go", written under the range lock once the deadline (the earlier
    of ``timeout`` and the absolute monotonic ``deadline``), cancellation,
    the socket, the recorded daemon ID and ``ready()`` (when given) allow it,
    then ``on_spawn(pid)`` of its launcher returns True, and the deadline,
    cancellation, socket and daemon ID allow it again. A check that fails
    before the record leaves the create unspawned. ``private`` output is
    parsed in memory only, so it is not redacted.
    """
    _require_local_docker_runtime()
    environment = _exec_environment(binding)
    socket_path = str(binding.get("socket"))
    if shutil.which("docker") is None or environment is None:
        return None
    from sandbox.services import BoundedProcessRunner
    runner = (BoundedProcessRunner(max_output=4 * 1_048_576, redact=False) if private
              else BoundedProcessRunner(max_output=65_536))
    argv = ["docker", "compose", "--env-file", os.devnull, "-p", project, "-f", str(path),
            "--project-directory", str(ROOT), *args]
    deadline = min(time.monotonic() + timeout, deadline if deadline is not None else float("inf"))

    def allowed(*, before_record: bool) -> bool:
        try:
            state = None if cancellation is None else cancellation.terminal_status()
        except Exception:  # noqa: BLE001 - an unanswerable probe stops the launch
            return False
        if state is not None or time.monotonic() >= deadline:
            return False
        # The daemon behind a stable socket path can change (a forwarder
        # switching upstreams keeps the inode): ask it, not only the file.
        if exec_socket(binding, strict=True) != binding.get("socket_id"):
            return False
        if before_record and ready is not None:
            try:
                if not ready():
                    return False
            except Exception:  # noqa: BLE001 - an unanswerable check stops the launch
                return False
        return time.monotonic() < deadline
    with range_compose_session(instance, args,
                               compose_config=lambda name: _stack_config(name, binding)):
        if _socket_identity(socket_path) != binding.get("socket_id"):
            return None
        # One budget: the range-lock wait counts against it, with no floor.
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        if on_spawn is None:
            result = runner.run(argv, cwd=str(ROOT), env=environment, timeout=remaining,
                                cancellation=cancellation, start_new_session=False)
        else:
            read, write = os.pipe()
            open_ends = {read, write}

            def spawned(pid):
                os.close(read)
                open_ends.discard(read)
                try:
                    # Compose connects only after "go", checked before the
                    # record (a refusal leaves the create unspawned) and after it.
                    if (allowed(before_record=True) and on_spawn(pid)
                            and allowed(before_record=False)):
                        os.write(write, b"go\n")
                finally:
                    os.close(write)
                    open_ends.discard(write)
            try:
                result = runner.run(["/bin/sh", "-c", _EXEC_GATE, "sh", *argv], cwd=str(ROOT),
                                    env=environment, timeout=remaining, cancellation=cancellation,
                                    start_new_session=False, stdin=read, on_spawn=spawned)
            finally:
                for descriptor in open_ends:
                    with contextlib.suppress(OSError):
                        os.close(descriptor)
        if _socket_identity(socket_path) != binding.get("socket_id"):
            return None
    return result


def _stack_config(instance: str, binding: dict, *services: str, timeout: float = 60) -> dict:
    """The stack's resolved Compose config (of ``services`` when named), read on the recorded endpoint.

    The output is parsed in memory, never shown, so it is not redacted.
    """
    environment = _exec_environment(binding)
    if environment is None:
        raise ValueError("the recorded Docker endpoint is invalid")
    from sandbox.services import BoundedProcessRunner
    result = BoundedProcessRunner(max_output=16 * 1_048_576, redact=False).run(
        [*_compose_base(instance), "--project-directory", str(ROOT), "config", "--format", "json",
         *services], cwd=str(ROOT), env=environment, timeout=timeout, start_new_session=False)
    if result.returncode != 0 or result.termination_reason is not None or result.stdout_truncated:
        raise ValueError("docker compose config of the stack failed")
    return json.loads(result.stdout)


class ExecStackNotUp(ValueError):
    """Docker answered that something the wp service needs does not exist: the stack is not up."""


class ExecEngineUnavailable(RuntimeError):
    """The recorded engine did not answer a probe, so nothing about the stack is known."""


_ABSENT = ("no such", "not found")


def _probe(binding: dict, socket: str | None, *args: str):
    """One preflight probe: the result when it succeeded, None when Docker confirmed absence.

    Absence counts only when the recorded daemon still answers and its error
    says so; any other failure raises ``ExecEngineUnavailable``.
    """
    if socket is None:
        raise ExecEngineUnavailable("the recorded Docker engine no longer answers at its recorded socket")
    result = exec_docker(binding, *args, socket=socket)
    if _exec_ok(result):
        return result
    if (result is not None and result.termination_reason is None
            and any(word in (result.stderr or "").lower() for word in _ABSENT)
            and exec_socket(binding, strict=True) == socket):
        return None
    raise ExecEngineUnavailable(f"the recorded Docker engine did not answer docker {args[0]}")


def _stack_container(binding: dict, stack: str, service: str) -> str:
    """The ID of the stack service's one container, for volumes_from and network_mode."""
    listed = _probe(
        binding, exec_socket(binding, strict=True),
        "ps", "-aq", "--no-trunc", "--filter", f"label=com.docker.compose.project={stack}",
        "--filter", f"label=com.docker.compose.service={service}",
        "--filter", "label=com.docker.compose.oneoff=False")
    if listed is None:
        raise ExecEngineUnavailable("the recorded Docker engine did not list the stack's containers")
    found = listed.stdout.split()
    if not found:
        raise ExecStackNotUp(f"the wp service uses service {service!r}, which has no container")
    if len(found) != 1:
        raise ValueError(f"the wp service uses service {service!r}, which has "
                         f"{'no container' if not found else 'several containers'}; run sb up first")
    return found[0]


def _container_inspect(binding: dict, container: str, form: str) -> str:
    result = _probe(binding, exec_socket(binding, strict=True),
                    "inspect", "--type", "container", "--format", form, container)
    if result is None:
        raise ExecStackNotUp(f"container {container!r} used by the wp service does not exist")
    return result.stdout.strip()


def _exec_reference(binding: dict, stack: str, reference: dict) -> str:
    """The container a reference names now."""
    if reference["kind"] == "container":
        return _container_inspect(binding, reference["name"], "{{.Id}}")
    return _stack_container(binding, stack, reference["service"])


def exec_references_unchanged(binding: dict, references: dict) -> str | None:
    """None, or which container a ``service:``/``container:`` reference names now instead."""
    for reference in references.get("items", ()):
        try:
            current = _exec_reference(binding, references["stack"], reference)
        except (ValueError, ExecEngineUnavailable) as exc:
            return str(exc)
        if current != reference["container"]:
            return (f"the container behind {reference['kind']} "
                    f"{reference.get('service') or reference.get('name')!r} changed")
    return None


def _volumes_from_mounts(binding: dict, container: str, mode: str) -> list[dict]:
    """volumes_from as explicit mounts, so each mount's access mode is ours to state and check."""
    mounts = json.loads(_container_inspect(binding, container, "{{json .Mounts}}") or "[]")
    converted = []
    for mount in mounts or []:
        read_only = mode == "ro" or not mount.get("RW", True)
        target = _escape_compose(str(mount.get("Destination") or ""))
        if mount.get("Type") == "volume" and mount.get("Name"):
            # nocopy: native volumes_from never copies image content into the
            # volume; a converted mount would, at create, even when read-only.
            converted.append({"type": "volume", "source": mount["Name"], "target": target,
                              "read_only": read_only, "volume": {"nocopy": True}})
        elif mount.get("Type") == "bind" and mount.get("Source"):
            converted.append({"type": "bind", "source": _escape_compose(mount["Source"]),
                              "target": target, "read_only": read_only})
        else:
            raise ValueError(f"volumes_from mount type {mount.get('Type')!r} is not supported")
    return converted


def _escape_compose(value: str) -> str:
    return value.replace("$", "$$")


def exec_service_definition(instance: str, binding: dict, *, job_id: str, project: str,
                            argv, deadline: float | None = None) -> tuple[dict, dict]:
    """A one-off copy of the instance's ``wp`` service as its own Compose project.

    Returns ``(definition, references)``. Taken from the resolved Compose
    config of ``wp`` (named explicitly, so a profiled service is included),
    read on the recorded endpoint: image, volumes, networks, user and
    environment match the service. The stack's networks and named volumes are
    attached as ``external``; ``volumes_from`` becomes the source container's
    mounts, listed explicitly with their access mode; a ``service:``
    network_mode becomes that container's ID. ``references`` records each
    container so ``exec_references_unchanged`` can check it again. Ports,
    dependencies, health checks, restarts and the container name are
    dropped. The config output already escapes ``$``; only values added here
    are escaped. The log is capped (EXEC_LOG_OPTIONS). The stack's config is
    read within ``deadline`` (absolute, monotonic). Raises ``ExecStackNotUp``
    when Docker says a referenced container does not exist,
    ``ExecEngineUnavailable`` when the engine does not answer, and
    ValueError when the service cannot be copied.
    """
    budget = 60.0 if deadline is None else min(60.0, deadline - time.monotonic())
    if budget <= 0:
        raise ValueError("the command's time ran out before its service was read")
    config = _stack_config(instance, binding, "wp", timeout=budget)
    wp = dict((config.get("services") or {}).get("wp") or {})
    if not wp.get("image"):
        raise ValueError("the wp service names no image")
    stack = config.get("name") or project_name(instance)
    references = {"stack": stack, "items": []}
    for key in _EXEC_DROPPED_KEYS:
        wp.pop(key, None)
    definition = {"name": project, "services": {}}
    mode = wp.get("network_mode")
    if isinstance(mode, str) and mode.startswith("service:"):
        service = mode[len("service:"):]
        container = _stack_container(binding, stack, service)
        references["items"].append({"kind": "network_mode", "service": service, "container": container})
        wp["network_mode"] = "container:" + container
        wp.pop("networks", None)
    elif mode is None:
        declared = config.get("networks") or {}
        networks = wp.get("networks") or {"default": None}
        external = {}
        for name in networks:
            top = declared.get(name)
            if not isinstance(top, dict):
                raise ValueError(f"the wp service's network {name!r} is not declared")
            external[name] = {"external": True, "name": top.get("name") or f"{stack}_{name}"}
        wp["networks"] = {name: {} for name in networks}
        definition["networks"] = external
    volumes = {}
    declared = config.get("volumes") or {}
    for item in wp.get("volumes") or []:
        if isinstance(item, dict) and item.get("type") == "volume" and item.get("source"):
            top = declared.get(item["source"])
            if not isinstance(top, dict):
                raise ValueError(f"the wp service's volume {item['source']!r} is not declared")
            volumes[item["source"]] = {"external": True,
                                       "name": top.get("name") or f"{stack}_{item['source']}"}
    mounts = list(wp.get("volumes") or [])
    targets = {item.get("target") for item in mounts if isinstance(item, dict)}
    for entry in wp.pop("volumes_from", None) or []:
        kind, _, rest = str(entry).partition(":")
        if kind == "container":
            name, _, access = rest.partition(":")
            container = _container_inspect(binding, name, "{{.Id}}")
            references["items"].append({"kind": "container", "name": name, "container": container})
        else:
            service, access = rest.partition(":")[::2] if kind == "service" else (kind, rest)
            container = _stack_container(binding, stack, service)
            references["items"].append({"kind": "volumes_from", "service": service,
                                        "container": container})
        for mount in _volumes_from_mounts(binding, container, access):
            if mount["target"] in targets:
                continue
            targets.add(mount["target"])
            mounts.append(mount)
            if mount["type"] == "volume":
                volumes.setdefault(mount["source"], {"external": True, "name": mount["source"]})
    if mounts:
        wp["volumes"] = mounts
    if volumes:
        definition["volumes"] = volumes
    for section in ("secrets", "configs"):
        names = [item if isinstance(item, str) else (item or {}).get("source")
                 for item in wp.get(section) or []]
        if names:
            top = config.get(section) or {}
            definition[section] = {name: top[name] for name in names if name in top}
    wp.update({"entrypoint": [_escape_compose(argv[0])],
               "command": [_escape_compose(item) for item in argv[1:]],
               "labels": {EXEC_LABEL_JOB: job_id, EXEC_LABEL_BINDING: binding["binding"]},
               "logging": {"driver": "json-file", "options": dict(EXEC_LOG_OPTIONS)},
               "restart": "no", "pull_policy": "never", "tty": False, "stdin_open": False})
    definition["services"][EXEC_SERVICE] = wp
    return definition, references


def exec_prerequisites(binding: dict, definition: dict) -> str | None:
    """None, or which of the stack's external networks and volumes Docker says does not exist.

    Raises ``ExecEngineUnavailable`` when the recorded engine does not
    answer, which is not a stack that is down.
    """
    socket = exec_socket(binding, strict=True)
    for section, noun in (("networks", "network"), ("volumes", "volume")):
        for item in (definition.get(section) or {}).values():
            if not item.get("external"):
                continue
            if _probe(binding, socket, noun, "inspect", "--format", "{{.Name}}", item["name"]) is None:
                return f"the stack's {noun} {item['name']!r} does not exist"
    return None


def _exec_volume_keys(service: dict) -> list:
    return [(item.get("type"), item.get("source"), item.get("target"), bool(item.get("read_only")),
             bool((item.get("volume") or {}).get("nocopy")))
            for item in service.get("volumes") or [] if isinstance(item, dict)]


def exec_definition_round_trips(binding: dict, instance: str, path, definition: dict, *,
                                deadline: float | None = None) -> str | None:
    """Read the generated file back through Compose; None, or the field Compose read differently.

    Compose interpolates the file again, so a value whose escaping did not
    survive (``$`` read twice) shows up here, before anything is created. The
    output is compared in memory only, unredacted, and only a field name is
    reported.
    """
    result = exec_compose(binding, instance, definition["name"], path, "config", "--format",
                          "json", timeout=60, private=True, deadline=deadline)
    if not _exec_ok(result):
        return "Compose could not read the generated exec service"
    try:
        read = json.loads(result.stdout)["services"][EXEC_SERVICE]
    except (ValueError, KeyError, TypeError):
        return "Compose could not read the generated exec service"
    written = definition["services"][EXEC_SERVICE]
    for key in ("entrypoint", "command", "environment", "working_dir", "user", "network_mode"):
        if (read.get(key) or None) != (written.get(key) or None):
            return f"Compose read the exec service's {key} differently than it was written"
    if _exec_volume_keys(read) != _exec_volume_keys(written):
        return "Compose read the exec service's volumes differently than they were written"
    return None


def _typed_collision(result):
    """Docker's overlap error on a granted subnet becomes the typed refusal."""
    from sandbox.remote_network.override import classify_create_failure
    stderr = getattr(result, "stderr", None)
    refusal = classify_create_failure(stderr) if isinstance(stderr, str) else None
    if refusal is None:
        return result
    return subprocess.CompletedProcess(getattr(result, "args", []), result.returncode,
                                       stdout=getattr(result, "stdout", ""),
                                       stderr=f"{refusal['code']}: {refusal['message']}")


_RANGE_CREATES = (("up",), ("create",), ("run",))


def _prepare_ranges(ranges, instance: str) -> str | None:
    """Allocate before a network-creating command; a refusal line or None."""
    from sandbox.remote_network import runtime as range_runtime
    try:
        ranges.prepare(instance)
    except range_runtime.RangeError as exc:
        return range_runtime.describe(exc)
    except (subprocess.SubprocessError, OSError, ValueError) as exc:
        return f"range_prepare_failed: could not read the stack's networks ({type(exc).__name__})"
    return None


@contextlib.contextmanager
def range_compose_session(instance: str, args, *, compose_config=None):
    """Range override arguments for a Compose call run outside ``compose()``.

    Detached job launches, piped ``wp eval-file`` and the MCP server build
    their own argv and run it inside this context, passing the yielded
    arguments after their ``-f``. For a command that can create networks the
    allocation is prepared and the shared lifecycle lock is held until the
    context exits, so a volume-removing ``down`` cannot free the grant while
    the command runs. The yielded descriptors hold that lock: a caller that
    hands the command to a detached process passes them (``pass_fds``) so the
    lock lasts as long as that process. Raises ``RuntimeError`` with the
    refusal line; yields ``([], ())`` on a host without ranges.
    ``compose_config`` reads the stack's config instead of ``_compose_config``
    (WordPress exec reads it on its recorded engine).
    """
    from sandbox.remote_network import runtime as range_runtime
    ranges = range_runtime.default_runtime(compose_config=compose_config or _compose_config,
                                           workspace_of=_range_workspace)
    if ranges is None:
        yield [], ()
        return
    if tuple(args)[:1] not in _RANGE_CREATES:
        yield ranges.compose_args(instance), ()
        return
    with ranges.lifecycle(instance) as descriptor:
        refusal = _prepare_ranges(ranges, instance)
        if refusal is not None:
            raise RuntimeError(refusal)
        yield ranges.compose_args(instance), (() if descriptor is None else (descriptor,))


def _compose_base(instance: str) -> list[str]:
    return ["docker", "compose", "-p", project_name(instance), "-f", str(compose_file(instance))]


def _range_workspace(instance: str) -> str | None:
    """The workspace (deployment-root name) an instance's stack belongs to."""
    root = (registry_find_instance(instance) or {}).get("root")
    return Path(root).name if isinstance(root, str) and root else None


def _compose_config(instance: str) -> dict:
    """The stack's effective Compose config, without any range override."""
    # check=False: `run` exits the process on failure, which would skip the
    # caller's rollback; a failure here is a handled preparation refusal.
    result = run([*_compose_base(instance), "--project-directory", str(ROOT),
                  "config", "--format", "json"], check=False, capture=True, timeout=60)
    if result.returncode != 0:
        raise subprocess.CalledProcessError(result.returncode, "docker compose config")
    return json.loads(result.stdout)


def docker_daemon_preflight(*, timeout: float = 5.0) -> dict[str, object]:
    """Return a bounded, read-only Docker engine readiness observation.

    ``ensure`` can otherwise spend its entire outer job timeout inside the
    first Compose call when Docker Desktop/OrbStack is stopped or its socket is
    unreachable.  Keep this probe deliberately narrower than ``setup``:
    starting a desktop engine is an operator action, while ensure must fail
    before writing local instance or registry state and provide a deterministic
    retry hint.  The public result never includes socket paths or raw stderr.
    """
    if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout) or timeout <= 0):
        raise ValueError("Docker daemon preflight timeout must be positive")
    from sandbox.config.local_runtime import (
        LocalRuntimeConfigError, remote_only_message,
    )
    try:
        selection = local_runtime_selection()
    except LocalRuntimeConfigError as exc:
        return {"ok": False, "code": "local_runtime_invalid", "message": str(exc)}
    if selection.remote_only:
        return {"ok": False, "code": "local_runtime_none",
                "message": remote_only_message(selection)}
    if shutil.which("docker") is None:
        return {
            "ok": False,
            "code": "docker_cli_unavailable",
            "message": "Docker CLI is not installed or is not on PATH; install Docker Desktop/OrbStack and retry `sb ensure`.",
        }
    # A busy engine (many containers starting, a build in flight) can miss one
    # short probe while running fine. Retry with a growing budget before
    # declaring it unresponsive.
    budgets = (float(timeout), float(timeout) * 2, float(timeout) * 3)
    for attempt, budget in enumerate(budgets):
        try:
            result = run(
                ["docker", "info"], check=False, capture=True, timeout=budget,
            )
            break
        except subprocess.TimeoutExpired:
            if attempt + 1 < len(budgets):
                continue
            return {
                "ok": False,
                "code": "docker_daemon_timeout",
                "message": (f"Docker daemon did not respond after {len(budgets)} attempts "
                            f"({sum(budgets):g}s total); it may be stopped or busy. "
                            "Check Docker Desktop/OrbStack and retry `sb ensure`."),
            }
        except (OSError, subprocess.SubprocessError):
            return {
                "ok": False,
                "code": "docker_daemon_unavailable",
                "message": "Docker daemon is unavailable; start Docker Desktop/OrbStack and retry `sb ensure`.",
            }
    if getattr(result, "returncode", 1) != 0:
        return {
            "ok": False,
            "code": "docker_daemon_unavailable",
            "message": "Docker daemon is unavailable; start Docker Desktop/OrbStack and retry `sb ensure`.",
        }
    return {"ok": True, "code": "docker_daemon_ready"}


# Host-cached wp-cli phar, bind-mounted into every instance's `wp` container at
# /usr/local/bin/wp (one shared file — see _web_apache/_nginx volumes). The path
# uses ROOT, which is back-filled at call time, so it's computed in the function.
_WP_CLI_PHAR_URL = "https://raw.githubusercontent.com/wp-cli/builds/gh-pages/phar/wp-cli.phar"
_WP_CLI_BUILTIN: dict[str, bool] = {}  # per-process cache: instance → built-in wp present


def _sync_shipped_seeds() -> None:
    """Copy seed fixtures shipped in the repo (`sandbox/assets/seeds/`) into the
    base SEEDS_DIR if missing. Spec 009: seeds are a tracked repo ASSET (shared via
    git), but the running stacks read/mount SEEDS_DIR under the per-user base — so a
    fresh clone (empty base) still gets the demo content. Idempotent; never
    overwrites a user's own/edited seed of the same name."""
    shipped = ROOT / "sandbox" / "assets" / "seeds"
    if not shipped.is_dir():
        return
    SEEDS_DIR.mkdir(parents=True, exist_ok=True)
    for src in shipped.iterdir():
        if not src.is_file():
            continue
        dst = SEEDS_DIR / src.name
        if not dst.exists():
            try:
                shutil.copy2(src, dst)
            except OSError:
                pass


def _ensure_wp_cli_phar() -> None:
    """Download the wp-cli phar once into runtime/ (shared by all instances). It is
    bind-mounted read-only into each `wp` container so wp-cli runs via `exec` with no
    per-call `compose run` container (spec: built-in wp-cli per instance)."""
    phar = RUNTIME_DIR / "bin" / "wp-cli.phar"
    if phar.exists() and phar.stat().st_size > 0:
        return
    phar.parent.mkdir(parents=True, exist_ok=True)
    try:
        _download(_WP_CLI_PHAR_URL, phar)
        phar.chmod(0o755)
    except Exception:
        pass  # fall back to the wpcli `run` container if the download fails


def _wp_has_builtin_cli(instance: str, timeout: float | None = None) -> bool:
    """True if the instance's running `wp` container has the mounted wp binary.
    Doubles as a running-check (the exec fails if the container is down). Positive
    results are cached for the process; negatives are retried (transient downtime)."""
    if _WP_CLI_BUILTIN.get(instance):
        return True
    kwargs = {"instance": instance, "check": False, "capture": True, "stdin": subprocess.DEVNULL}
    if timeout is not None:
        kwargs["timeout"] = timeout
    r = compose("exec", "-T", "wp", "test", "-f", "/usr/local/bin/wp", **kwargs)
    ok = getattr(r, "returncode", 1) == 0
    if ok:
        _WP_CLI_BUILTIN[instance] = True
    return ok


def _wpcli_unleased(args: list[str], instance: str,
                    check: bool = True, capture: bool = False,
                    timeout: float | None = None):
    """Run wp-cli against an instance. Herd runs the HOST wp with --path; Docker
    runs the **built-in** wp (a host wp-cli.phar bind-mounted into the always-running
    `wp` container) via `exec -u www-data` — no per-call container. Falls back to the
    one-shot `wpcli` service container if the built-in isn't present yet (e.g. an
    instance not recreated since this landed, or the web container is down)."""
    # The synchronous CLI caller supplies its bounded timeout explicitly. Keep
    # legacy/internal callers' historical 300-second managed default when they
    # do not provide one, but never drop an explicit ``sb wp --timeout`` value.
    gateway_timeout = timeout if timeout is not None else 300
    gateway = _managed_execution_gate(
        instance, "wordpress.cli", "wordpress_cli", ("wp", *args),
        timeout=gateway_timeout,
    )
    if gateway is not None:
        return gateway
    if _is_herd_instance(instance):
        # Run wp-cli under the instance's PINNED PHP (php_version), not the
        # phar's default `php` — so plugin code, migrations, and `wp eval`
        # execute on the same PHP the web tier serves.
        return run([*_herd_wp_cmd(instance), f"--path={wp_dir(instance)}", *args],
                   check=check, capture=capture, timeout=timeout)
    # `wp db ...` shells out to the mysql/mysqldump client binary, which the fpm
    # (nginx) web image does NOT ship — only the dedicated `wpcli` service image
    # does. Route DB subcommands to that service so db query/reset/import/etc.
    # work on every server tier (the exec-into-web path 500s with
    # "env: 'mysql': No such file or directory" on nginx).
    needs_db_client = bool(args) and args[0] == "db"
    # The web image does not carry the mysql client.  Avoid even the built-in
    # CLI preflight for database commands so a bounded ``wp db`` call has one
    # timeout and one execution path (the dedicated wpcli service).
    if not needs_db_client:
        cli_available = (_wp_has_builtin_cli(instance, timeout=timeout)
                         if timeout is not None else _wp_has_builtin_cli(instance))
    else:
        cli_available = False
    # WP-CLI may invoke its configured pager for help even when output is
    # captured. Neither managed image promises `less`, so force plain output
    # on both execution paths.
    if cli_available:
        # exec into the running web container as www-data (uid 33) so files stay
        # www-data-owned and no --allow-root is needed; same PHP the site serves.
        return compose("exec", "-e", "PAGER=cat", "-u", "www-data", "-T",
                       "wp", "wp", *args,
                       instance=instance, check=check, capture=capture,
                       timeout=timeout)
    return compose("run", "--rm", "-e", "PAGER=cat", "wpcli", *args,
                   instance=instance, check=check, capture=capture,
                   timeout=timeout)


def wpcli(args: list[str], instance: str,
          check: bool = True, capture: bool = False,
          timeout: float | None = None):
    """Run WP-CLI while publishing a bounded cross-process idle-stop lease."""
    from sandbox.activation.leases import instance_activity
    bounded = int(timeout if timeout is not None else 300)
    with instance_activity(instance, "wordpress_cli", ttl_seconds=min(604800, bounded + 60)):
        return _wpcli_unleased(args, instance, check=check, capture=capture, timeout=timeout)


def _managed_execution_gate(instance: str, capability: str, entry_path: str, argv: tuple[str, ...],
                            *, timeout: int = 300, config_file: str | None = None):
    """Refuse managed-native legacy execution until its adapter endpoint is wired.

    Compose instances return ``None`` and retain the exact historical path.
    A managed selection never reaches Docker, Herd, or the host while the
    adapter-native execution transport is unavailable.
    """
    from sandbox.application.context import execute_project, managed_native_instance_selected
    from sandbox.runtimes.base import ExecutionRequest

    owner = (managed_native_instance_selected(instance, config_file=config_file)
             if config_file is not None else managed_native_instance_selected(instance))
    if owner is None:
        return None
    if capability == "wordpress.cli":
        from sandbox.wp_argv import requires_stdin
        wp_args = list(argv[1:] if argv and argv[0] == "wp" else argv)
        if requires_stdin(wp_args):
            raise RuntimeError(
                "managed-native wp does not support stdin; pass the value as an argument, or for eval-file, a path"
            )
    root, label = owner
    request = ExecutionRequest(str(root), label, entry_path, tuple(argv), timeout,
                               config_file)
    execution = execute_project(load_config(), request)
    stdout = str(execution.data.get("stdout", ""))
    stderr = str(execution.data.get("stderr", ""))
    return _types.SimpleNamespace(returncode=execution.exit_code, stdout=stdout, stderr=stderr,
                                  managed_native=True, execution=execution)


def write_env_for_compose(cfg: dict) -> None:
    """Legacy: materialize values for the checked-in docker-compose.yml.

    Pre-multi-instance, this wrote a `.env` file consumed by
    `docker-compose.yml` (the checked-in file). The new flow ignores
    that file entirely — each instance has its own generated compose
    file with values baked in. We keep this function so anyone calling
    it from out-of-tree code (or older skills) still gets a valid
    `.env`, but the multi-instance code path doesn't depend on it.

    When SANDBOX_HOME is explicitly set to a non-empty value, no checkout
    `.env` is written so isolated state runs do not mutate the shared checkout.
    """
    if os.environ.get("SANDBOX_HOME"):
        return
    rt = cfg.get("runtime", {})
    plugins_home = _plugins_home(cfg)
    env = ROOT / ".env"
    env.write_text(
        f"WP_PORT={rt.get('wordpress_port', 8088)}\n"
        f"DB_PORT={rt.get('db_port', 3307)}\n"
        f"MAILPIT_PORT={rt.get('mailpit_port', 8025)}\n"
        f"SANDBOX_PLUGINS_HOST={plugins_home}\n"
    )


def _web_services(server: str) -> list[str]:
    """Long-running services to boot for an instance. The nginx server adds
    an `nginx` sidecar in front of the php-fpm `wp` service; apache and
    litespeed are single web containers (`wp`)."""
    base = ["wp", "db", "mailpit"]
    if server == "nginx":
        base.insert(1, "nginx")
    return base


def _docker_preflight() -> int:
    """Check prerequisites are usable. Returns problem count. For each missing
    prerequisite, offer to install it (interactive, default No)."""
    problems = 0
    print("\nPrerequisites:")
    pm, sudo = _pkg_manager()

    # Python — script wouldn't have started without it, but warn on too-old
    # versions and on missing `venv` module (Debian/Ubuntu split it out, which
    # silently breaks .cli-venv and mcp/wp-server/.venv).
    py_ver = sys.version_info
    if (py_ver.major, py_ver.minor) < (3, 9):
        problems += 1
        print(f"  ✗ Python {py_ver.major}.{py_ver.minor} is too old (need 3.9+)")
        cmd = ({"brew": "brew install python@3.12",
                "apt": "sudo apt-get install -y python3.12 python3.12-venv",
                "dnf": "sudo dnf install -y python3.12",
                "pacman": "sudo pacman -S --noconfirm python",
                "zypper": "sudo zypper install -y python3"}.get(pm))
        if cmd:
            print("      A newer python3 lives alongside the old one — install it,")
            print("      then re-run `./sb setup` (it'll use the newer version).")
            _offer_install("python 3.12", cmd)
        else:
            print("      → install Python 3.9+ (or use pyenv: https://github.com/pyenv/pyenv)")
    else:
        print(f"  ✓ python {py_ver.major}.{py_ver.minor}.{py_ver.micro}")

    r = subprocess.run([sys.executable, "-m", "venv", "--help"],
                       capture_output=True, text=True)
    if r.returncode != 0:
        problems += 1
        print("  ✗ python3 `venv` module not available")
        print("      (needed to build .cli-venv and mcp/wp-server/.venv)")
        # Almost always Debian/Ubuntu splitting venv out. Offer the apt install.
        if pm == "apt":
            if _offer_install("python3-venv", "sudo apt-get install -y python3-venv"):
                problems -= 1  # fixed in place
        else:
            print("      → install your distro's python3 venv package")
    else:
        print("  ✓ python3 -m venv works")

    docker_bin = shutil.which("docker")
    if not docker_bin:
        problems += 1
        print("  ✗ docker not found in PATH")
        if pm == "brew":
            print("      Install Docker Desktop or OrbStack, then start it so the")
            print("      Docker CLI and Compose plugin can reach its engine.")
            if _offer_install("Docker Desktop", "brew install --cask docker"):
                print("      → now OPEN Docker Desktop once, then re-run `./sb setup`.")
        elif pm == "pacman":
            # docker + docker-compose are official Arch `extra` packages —
            # verified live (pacman -Si docker / docker-compose, both present).
            if _offer_install("docker + docker-compose",
                              "sudo pacman -S --noconfirm docker docker-compose "
                              "&& sudo systemctl enable --now docker.service"):
                user = os.environ.get("USER", "$USER")
                print(f"      → add yourself to the docker group, then re-login:")
                print(f"          sudo usermod -aG docker {user}")
                print(f"          newgrp docker   # or log out/in")
                print(f"        then re-run:  ./sb setup")
        else:
            print("      → install Docker: https://docs.docker.com/get-docker/")
        return problems
    print(f"  ✓ docker found ({docker_bin})")

    r = subprocess.run(["docker", "info"], capture_output=True, text=True)
    if r.returncode != 0:
        # On Linux, distinguish "daemon down" from "I'm not in the docker group"
        # (daemon up, but this user can't reach the socket) — different fix.
        if sys.platform != "darwin":
            sudo_ok = subprocess.run(["sudo", "-n", "docker", "info"],
                                     capture_output=True).returncode == 0
            err = (r.stderr or "")
            if sudo_ok or "permission denied" in err.lower():
                problems += 1
                user = os.environ.get("USER", "$USER")
                print("  ✗ docker is running, but this user can't access it")
                print(f"      → add yourself to the docker group, then re-login:")
                print(f"          sudo usermod -aG docker {user}")
                print(f"          newgrp docker   # or log out/in")
                print(f"        then re-run:  ./sb setup")
                return problems
        problems += 1
        engine = "Docker"
        if sys.platform == "darwin":
            context = subprocess.run(["docker", "context", "show"],
                                     capture_output=True, text=True)
            if context.returncode == 0 and context.stdout.strip() == "orbstack":
                engine = "OrbStack"
        print(f"  ✗ docker is installed but {engine} is not running")
        start_cmd = (f"open -a {engine}" if sys.platform == "darwin"
                     else "sudo systemctl start docker")
        if _offer_install(engine, start_cmd, verb="Start"):
            # Give the daemon a moment, then re-check so setup can continue.
            import time
            print("      waiting for the Docker daemon…")
            for _ in range(20):
                time.sleep(1)
                if subprocess.run(["docker", "info"], capture_output=True).returncode == 0:
                    print("  ✓ docker daemon running")
                    problems -= 1
                    break
            else:
                print("      still not ready — wait a few seconds, then re-run `./sb setup`.")
        if problems:
            return problems
    else:
        print("  ✓ docker daemon running")

    r = subprocess.run(["docker", "compose", "version"],
                       capture_output=True, text=True)
    if r.returncode != 0:
        problems += 1
        print("  ✗ `docker compose` plugin not available")
        print("      (it ships with Docker Desktop and OrbStack; otherwise this")
        print("       usually means an older Docker engine without the v2 plugin)")
        print("      → install Compose v2: https://docs.docker.com/compose/install/")
    else:
        print(f"  ✓ {r.stdout.strip()}")
    return problems


def _is_server(args) -> bool:
    """Headless/server mode: skip the desktop-only steps (clean-URL proxy +
    mkcert + GUI askpass, Claude MCP wiring, browser auto-open). True when
    --server is passed, SANDBOX_SERVER=1 is set, or we auto-detect a headless
    box (not macOS, no claude CLI, and no controlling terminal)."""
    if getattr(args, "server", False):
        return True
    if os.environ.get("SANDBOX_SERVER") == "1":
        return True
    return (sys.platform != "darwin"
            and shutil.which("claude") is None
            and not sys.stdin.isatty())


def _web_image(server: str, php=None, wp=None, explicit=None) -> str:
    """Resolve the web-tier container image for a server stack + version pins.

    WordPress version is intentionally excluded from the image tag — following
    @wordpress/env's approach: use a PHP-only base image and download the exact
    WP version inside the container via `wp core download --version=X.Y.Z`.
    This avoids 'manifest unknown' errors when Docker Hub hasn't published a
    patch-level tag yet (e.g. wordpress:6.9.4-php8.1 may not exist, but
    wordpress:php8.1 always does).

    An explicit, non-default `wordpress_image` from sandbox.yml always wins.
    No pins → the per-server default (latest)."""
    if explicit and explicit not in ("wordpress:latest", "wordpress"):
        return explicit
    if server == "litespeed":
        return f"litespeedtech/openlitespeed:1.8.2-lsphp{(php or '8.3').replace('.', '')}"
    fpm = "-fpm" if server == "nginx" else ""
    if php:
        return f"wordpress:php{php}{fpm}"
    return "wordpress:php8.3-fpm" if server == "nginx" else "wordpress:latest"


def _extension_plan_requirements(requirements):
    """Return a detached plan input with the profile's safe image fallback.

    ``wordpress@1`` requires an image capability, but intentionally does not
    force a project to name GD or Imagick.  Until a fresh observation exists,
    the official child-image path uses the catalogued GD recipe.  Explicitly
    disabling GD leaves the profile unsatisfied (and therefore fails closed)
    instead of silently overriding user intent.  No package, URL, or command
    from the project config can enter this mapping.
    """
    if hasattr(requirements, "to_dict") and callable(requirements.to_dict):
        requirements = requirements.to_dict()
    if not isinstance(requirements, dict):
        requirements = dict(requirements)
    result = {
        str(key): value for key, value in requirements.items()
        if key in {"profile", "extensions"}
    }
    extensions = result.get("extensions", {})
    if not isinstance(extensions, dict):
        extensions = dict(extensions)
    else:
        extensions = dict(extensions)
    profile = result.get("profile")
    if profile == "wordpress@1":
        # A raw scaffold intentionally contains only the immutable profile.
        # Expand its required assertions here as well as in the config model,
        # so direct callers and older persisted blocks do not fail with a
        # misleading ``profile_required_missing`` error before Docker starts.
        for required in (
                "curl", "dom", "exif", "fileinfo", "hash", "json", "mbstring",
                "mysqli", "openssl", "pcre", "xml"):
            extensions.setdefault(required, True)
    gd = extensions.get("gd")
    imagick = extensions.get("imagick")
    if profile == "wordpress@1" and gd is None and imagick is None:
        extensions["gd"] = True
    elif profile == "wordpress@1" and gd is None and imagick is False:
        # The profile cannot be satisfied by the unsupported Imagick path;
        # retain the explicit disable so the resolver returns missing_capability.
        pass
    result["extensions"] = extensions
    return result


def _instance_extension_plan(inst_cfg: dict, server: str, *, requirements=None,
                             parent_digests=None):
    """Return a pure PHP-extension child-image plan when one is requested.

    Image digest resolution is deliberately an input to the planner.  The
    normal Compose path has no extension requirements and remains byte-for-
    byte compatible; opting in without a resolved digest fails before a
    generated Compose file can point at an unverifiable child image.
    """
    requirements = (requirements if requirements is not None else
                    inst_cfg.get("php_extensions", inst_cfg.get("phpExtensions")))
    if requirements in (None, {}, {"extensions": {}}):
        return None
    requirements = _extension_plan_requirements(requirements)
    from sandbox.php_extensions.compose_builder import plan_compose_extension_images

    parent_image = _web_image(
        server, inst_cfg.get("php_version"), inst_cfg.get("wp_version"),
        inst_cfg.get("wordpress_image"),
    )
    wpcli_image = inst_cfg.get("wpcli_image") or _cli_image(inst_cfg.get("php_version"))
    if parent_digests is None:
        parent_digests = inst_cfg.get("php_extension_parent_digests")
        if not isinstance(parent_digests, dict):
            parent_digests = inst_cfg.get("phpExtensionParentDigests")
    parent_digest = (
        inst_cfg.get("php_extension_parent_digest")
        or inst_cfg.get("phpExtensionParentDigest")
        or inst_cfg.get("wordpress_image_digest")
        or inst_cfg.get("wordpressImageDigest")
        or ((parent_digests or {}).get("web") if isinstance(parent_digests, dict) else None)
    )
    wpcli_parent_digest = (
        inst_cfg.get("wpcli_image_digest")
        or inst_cfg.get("wpcliImageDigest")
        or ((parent_digests or {}).get("wpcli") if isinstance(parent_digests, dict) else None)
    )
    # A digest embedded in an image reference remains valid; otherwise the
    # planner emits a clear preflight error instead of inventing a fingerprint.
    return plan_compose_extension_images(
        requirements,
        parent_image=parent_image,
        wpcli_image=wpcli_image,
        parent_digest=parent_digest,
        wpcli_parent_digest=wpcli_parent_digest,
        server=server,
        php_version=inst_cfg.get("php_version"),
        platform=inst_cfg.get("platform"),
        architecture=inst_cfg.get("architecture") or inst_cfg.get("arch"),
        expected_digest=inst_cfg.get("php_extension_digest") or inst_cfg.get("phpExtensionDigest"),
    )


_PHP_EXTENSION_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$", re.IGNORECASE)
_PHP_EXTENSION_PARENT_RE = re.compile(
    r"^(?P<repo>wordpress)(?::(?P<tag>[a-z0-9][a-z0-9._-]*))?"
    r"(?:@(?P<digest>sha256:[0-9a-f]{64}))?$", re.IGNORECASE,
)


def _parent_image_reference(image: str, *, role: str, server: str) -> tuple[str, str | None]:
    """Validate a parent reference before any pull/inspect side effect."""
    if role == "web" and server not in {"apache", "nginx"}:
        raise ValueError(
            f"phpExtensions child-image provisioning supports official Apache/nginx only; "
            f"{server!r} is validate-only"
        )
    if not isinstance(image, str) or not image.strip():
        raise ValueError(f"phpExtensions {role} parent image is missing")
    match = _PHP_EXTENSION_PARENT_RE.fullmatch(image.strip())
    if not match:
        raise ValueError(
            f"phpExtensions {role} parent image must be an official wordpress image"
        )
    tag = match.group("tag") or "latest"
    if role == "wpcli":
        if not tag.startswith("cli"):
            raise ValueError("phpExtensions wpcli parent image must be wordpress:cli")
    elif server == "nginx" and not tag.endswith("-fpm"):
        raise ValueError("phpExtensions nginx parent image must be official wordpress FPM")
    elif server == "apache" and tag.startswith("cli"):
        raise ValueError("phpExtensions Apache parent image cannot be wordpress:cli")
    return image.strip(), match.group("digest")


def _repo_digest_for_image(image: str, output: str) -> str | None:
    """Extract a registry digest from bounded ``docker image inspect`` output."""
    candidates: list[str] = []
    try:
        parsed = json.loads(output or "")
        if isinstance(parsed, list):
            candidates.extend(str(item) for item in parsed if isinstance(item, str))
        elif isinstance(parsed, str):
            candidates.append(parsed)
    except (TypeError, ValueError):
        candidates.extend((output or "").splitlines())
    image_repo = image.split("@", 1)[0].lower()
    # Official references in this feature have no registry port; the tag is
    # not part of RepoDigests (``wordpress:cli-php8.3`` -> ``wordpress@...``).
    if ":" in image_repo.rsplit("/", 1)[-1]:
        image_repo = image_repo.rsplit(":", 1)[0]
    for candidate in candidates:
        candidate = candidate.strip().strip('"')
        if "@" not in candidate:
            continue
        repo, digest = candidate.rsplit("@", 1)
        repo = repo.lower()
        if repo.startswith("docker.io/"):
            repo = repo.removeprefix("docker.io/")
        if repo.startswith("index.docker.io/"):
            repo = repo.removeprefix("index.docker.io/")
        if repo.startswith("registry-1.docker.io/"):
            repo = repo.removeprefix("registry-1.docker.io/")
        repo = repo.removeprefix("library/")
        if repo in {image_repo, "docker.io/library/" + image_repo,
                    "index.docker.io/library/" + image_repo,
                    "registry-1.docker.io/library/" + image_repo} \
                and _PHP_EXTENSION_DIGEST_RE.fullmatch(digest):
            return digest.lower()
    return None


def _resolve_php_extension_parent_digest(image: str, *, role: str, server: str,
                                         provided: str | None = None,
                                         timeout: float = 60) -> str:
    """Resolve a trusted official image digest using the bounded Docker adapter.

    Existing adapter-produced digests are reusable only when structurally
    valid.  A new scaffold has no hidden digest requirement: it resolves a
    local image or performs one bounded pull, then inspects the registry digest.
    """
    image, embedded = _parent_image_reference(image, role=role, server=server)
    if provided is not None:
        if not isinstance(provided, str) or not _PHP_EXTENSION_DIGEST_RE.fullmatch(provided):
            raise ValueError(f"phpExtensions {role} parent digest is invalid")
        return provided.lower()
    if embedded:
        return embedded.lower()

    def inspect():
        return run(
            ["docker", "image", "inspect", "--format", "{{json .RepoDigests}}", image],
            check=False, capture=True, timeout=timeout,
        )

    result = inspect()
    digest = _repo_digest_for_image(image, getattr(result, "stdout", "")) \
        if getattr(result, "returncode", 1) == 0 else None
    if digest:
        return digest
    pull = run(["docker", "pull", image], check=False, capture=True, timeout=timeout)
    if getattr(pull, "returncode", 1) != 0:
        detail = (getattr(pull, "stderr", "") or getattr(pull, "stdout", "") or "").strip()
        raise ValueError(
            f"phpExtensions {role} parent image could not be pulled: {detail[:400]}"
        )
    result = inspect()
    digest = _repo_digest_for_image(image, getattr(result, "stdout", "")) \
        if getattr(result, "returncode", 1) == 0 else None
    if not digest:
        raise ValueError(
            f"phpExtensions {role} parent image has no trusted repository digest"
        )
    return digest


_PHP_EXTENSION_LABEL_DIGEST = "org.sandbox.php-extensions.digest"
_PHP_EXTENSION_LABEL_ROLE = "org.sandbox.php-extensions.role"
_PHP_EXTENSION_LABEL_PROVENANCE = "org.sandbox.php-extensions.provenance"


def _extension_image_receipt(
    image: str,
    *,
    expected_digest: str,
    expected_role: str,
    expected_provenance: str,
    timeout: float,
) -> dict[str, str] | None:
    """Return a verified receipt for a Sandbox-owned child image tag.

    A successful ``docker image inspect`` is not enough: a mutable tag may
    point at an unrelated image after a cleanup or manual retag.  The image
    must carry the digest, role, and immutable catalog/provenance labels
    emitted by :func:`materialize_compose_extension_context`'s Dockerfile.
    ``None`` means missing, malformed, or mismatched and is intentionally
    treated as a cache miss by the bounded build lifecycle.
    """
    result = run(
        ["docker", "image", "inspect", "--format", "{{json .}}", image],
        check=False, capture=True, timeout=timeout,
    )
    if getattr(result, "returncode", 1) != 0:
        return None
    raw = (getattr(result, "stdout", "") or "").strip()
    try:
        document = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if isinstance(document, list):
        document = document[0] if document else None
    if not isinstance(document, Mapping):
        return None
    labels = document.get("Config")
    labels = labels.get("Labels") if isinstance(labels, Mapping) else None
    if not isinstance(labels, Mapping):
        # A few Docker-compatible adapters expose the flattened key in their
        # inspect document; accepting it keeps this verification adapter
        # portable without weakening the exact label comparisons.
        labels = document.get("Config.Labels")
    if not isinstance(labels, Mapping):
        return None
    observed = {
        "digest": str(labels.get(_PHP_EXTENSION_LABEL_DIGEST, "")).lower(),
        "role": str(labels.get(_PHP_EXTENSION_LABEL_ROLE, "")),
        "provenance": str(labels.get(_PHP_EXTENSION_LABEL_PROVENANCE, "")).lower(),
    }
    if (observed["digest"] != str(expected_digest).lower()
            or observed["role"] != expected_role
            or observed["provenance"] != str(expected_provenance).lower()):
        return None
    image_id = document.get("Id") or document.get("ID") or document.get("id")
    return {
        "image": image,
        "image_id": str(image_id) if image_id else "",
        **observed,
    }


def _extension_image_exists(image: str, *, timeout: float) -> bool:
    """Compatibility existence check for callers outside the build seam."""
    result = run(
        ["docker", "image", "inspect", "--format", "{{.Id}}", image],
        check=False, capture=True, timeout=timeout,
    )
    return getattr(result, "returncode", 1) == 0 and bool(
        (getattr(result, "stdout", "") or "").strip()
    )


def _build_php_extension_images(plan, *, timeout: float = 900) -> dict[str, str]:
    """Build both child images through Sandbox's bounded Docker command adapter."""
    from sandbox.php_extensions.compose_builder import materialize_compose_extension_context

    context = materialize_compose_extension_context(plan)
    built: dict[str, str] = {}
    expected_provenance = str(plan.web.provenance.get("recipe_catalog_digest", ""))
    if not expected_provenance:
        raise ValueError("phpExtensions plan is missing catalog provenance")
    for image_plan, dockerfile in (
            (plan.web, context / "Dockerfile.web"),
            (plan.wpcli, context / "Dockerfile.wpcli")):
        receipt = _extension_image_receipt(
            image_plan.image,
            expected_digest=plan.digest,
            expected_role=image_plan.role,
            expected_provenance=expected_provenance,
            timeout=min(timeout, 60),
        )
        if receipt is None:
            result = run(
                ["docker", "build", "--quiet", "--file", str(dockerfile),
                 "--tag", image_plan.image, str(context)],
                check=False, capture=True, timeout=timeout,
            )
            if getattr(result, "returncode", 1) != 0:
                detail = (getattr(result, "stderr", "") or
                          getattr(result, "stdout", "") or "").strip()
                raise ValueError(
                    f"phpExtensions {image_plan.role} child image build failed: {detail[:500]}"
                )
            receipt = _extension_image_receipt(
                image_plan.image,
                expected_digest=plan.digest,
                expected_role=image_plan.role,
                expected_provenance=expected_provenance,
                timeout=min(timeout, 60),
            )
        if receipt is None:
            raise ValueError(
                f"phpExtensions {image_plan.role} child image lacks the expected "
                "Sandbox digest/role/provenance labels after build"
            )
        built[image_plan.role] = image_plan.image
    return built


def prepare_php_extension_runtime(inst_cfg: dict, server: str | None = None,
                                  *, timeout: float = 900) -> dict | None:
    """Resolve, materialize, and build an opted-in official child-image pair.

    The returned data is safe to persist in the instance block.  Omitted
    ``phpExtensions`` returns ``None`` without inspecting Docker.  Custom
    images/LiteSpeed are rejected before a pull/build; only the reviewed
    official Apache/nginx path reaches Docker.
    """
    requirements = inst_cfg.get("php_extensions", inst_cfg.get("phpExtensions"))
    if requirements is None:
        return None
    server = (server or inst_cfg.get("server") or "nginx").strip().lower()
    effective = _extension_plan_requirements(requirements)
    # Validate the immutable catalog and provisioning boundary before deriving
    # parent images or invoking even a read-only Docker inspect.  In
    # particular, v1's observation-only imagick/xdebug requests must fail
    # without a pull, materialized context, or build side effect.
    from sandbox.php_extensions.compose_builder import normalize_requirements
    normalize_requirements(effective)
    parent_image = _web_image(
        server, inst_cfg.get("php_version"), inst_cfg.get("wp_version"),
        inst_cfg.get("wordpress_image"),
    )
    wpcli_image = inst_cfg.get("wpcli_image") or _cli_image(inst_cfg.get("php_version"))
    existing = inst_cfg.get("php_extension_parent_digests")
    if not isinstance(existing, dict):
        existing = inst_cfg.get("phpExtensionParentDigests")
    existing_images = inst_cfg.get("php_extension_parent_images")
    if not isinstance(existing_images, dict):
        existing_images = {}
    web_provided = ((existing or {}).get("web")
                    if existing_images.get("web") == parent_image
                    else None)
    cli_provided = ((existing or {}).get("wpcli")
                    if existing_images.get("wpcli") == wpcli_image
                    else None)
    parent_digests = {
        "web": _resolve_php_extension_parent_digest(
            parent_image, role="web", server=server,
            provided=web_provided,
            timeout=min(timeout, 120),
        ),
        "wpcli": _resolve_php_extension_parent_digest(
            wpcli_image, role="wpcli", server=server,
            provided=cli_provided,
            timeout=min(timeout, 120),
        ),
    }
    preflight = php_extension_preflight(
        {**inst_cfg, "php_extensions": effective,
         "php_extension_parent_digests": parent_digests},
        server,
    )
    plan = _instance_extension_plan(
        {**inst_cfg, "php_extensions": effective,
         "php_extension_parent_digests": parent_digests},
        server, requirements=effective, parent_digests=parent_digests,
    )
    if plan is None:
        raise ValueError("phpExtensions child-image plan was unexpectedly empty")
    built = _build_php_extension_images(plan, timeout=timeout)
    return {
        "plan": plan,
        "preflight": preflight,
        "parent_digests": parent_digests,
        "built_images": built,
    }


def _persist_php_extension_runtime(block: dict, prepared: dict) -> None:
    """Attach only adapter-produced identity to an instance block."""
    plan = prepared["plan"]
    block["php_extension_parent_digests"] = dict(prepared["parent_digests"])
    block["php_extension_parent_images"] = {
        "web": plan.web.parent_image,
        "wpcli": plan.wpcli.parent_image,
    }
    block["php_extension_digest"] = plan.digest
    block["platform"] = plan.platform
    block["architecture"] = plan.architecture


def php_extension_preflight(inst_cfg: dict, server: str | None = None,
                            *, parent_digests: Mapping[str, str] | None = None) -> dict | None:
    """Validate extension intent and return a deterministic build/readiness plan.

    This is intentionally side-effect free.  It resolves the immutable catalog
    and, when the caller has supplied trusted parent digests, computes the
    child-image plan.  A missing digest is an actionable preflight block rather
    than an invented fingerprint or an implicit Docker build.
    """
    requirements = inst_cfg.get("php_extensions", inst_cfg.get("phpExtensions"))
    if requirements is None:
        return None
    from sandbox.php_extensions.service import PhpExtensionService

    effective = _extension_plan_requirements(requirements)
    service = PhpExtensionService()
    resolution = service.resolve(effective)
    # A profile-only declaration is satisfiable by the reviewed GD child-image
    # fallback above.  Any other catalog failure blocks before state/runtime
    # mutation and preserves its stable issue code in the message.
    if not resolution.ok:
        issues = [issue for issue in resolution.issues
                  if issue.code != "missing_capability"]
        if issues:
            issue = issues[0]
            raise ValueError(f"phpExtensions preflight blocked ({issue.code}): {issue.message}")
        if not (effective.get("profile") == "wordpress@1" and
                effective.get("extensions", {}).get("gd") is True):
            issue = resolution.issues[0] if resolution.issues else None
            raise ValueError(
                "phpExtensions preflight blocked (missing_capability): "
                f"{issue.message if issue else 'WordPress requires GD or Imagick'}"
            )
        # Re-resolve after the deterministic GD fallback so status/readiness
        # carries the same effective requirement set as the image planner.
        resolution = service.resolve(effective)
    plan_cfg = inst_cfg
    if parent_digests is not None:
        plan_cfg = {**inst_cfg, "php_extension_parent_digests": dict(parent_digests)}
    plan = _instance_extension_plan(plan_cfg, server or inst_cfg.get("server", "nginx"),
                                    requirements=effective,
                                    parent_digests=parent_digests)
    return {
        "resolution": resolution.to_dict(),
        "requirements": effective,
        "plan": plan.as_dict() if plan is not None else None,
        "readiness": "ready" if plan is not None else "validate_only",
    }


_PHP_EXTENSION_PLANES = ("web", "cli", "exec", "phpunit")
_PHP_EXTENSION_FAILURE_CODES = frozenset({
    "missing", "version_mismatch", "version_unobservable",
    "unsupported_provisioning", "unsupported_disable", "plane_drift",
})
_PHP_EXTENSION_ISSUE_MESSAGES = {
    "missing": "required PHP extension is missing",
    "version_mismatch": "PHP extension version does not match the requirement",
    "version_unobservable": "PHP extension version cannot be observed",
    "unsupported_provisioning": "PHP extension provisioning is unsupported",
    "unsupported_disable": "disabling this PHP extension is unsupported",
    "plane_drift": "PHP extension observations differ between execution planes",
}
_PHP_EXTENSION_SAFE_VALUE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:+@|*-]{0,127}$")
_PHP_EXTENSION_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")


def _php_probe_runner(instance: str, plane: str):
    """Return one adapter-owned runner for the standalone PHP payload.

    Every branch remains argv-only and uses the already generated Compose/test
    execution service.  In particular, none of these commands invokes ``wp``
    or mounts a project, so a status/doctor check cannot bootstrap WordPress or
    mutate its database/uploads.
    """
    from sandbox.php_extensions.probe import ProbeResult, ProbeError

    if plane not in _PHP_EXTENSION_PLANES:
        raise ValueError(f"unknown PHP extension probe plane: {plane}")

    class _Runner:
        def run(self, argv, *, timeout=None):
            try:
                if plane == "phpunit":
                    # The test helper owns the resolved PHPUnit image/native
                    # adapter and applies the same finite timeout contract.
                    from sandbox.core._tests import _run_php_extension_probe
                    return _run_php_extension_probe(
                        instance, tuple(argv), timeout=timeout or 5,
                    )
                if _is_herd_instance(instance):
                    # Herd has no web/wpcli containers.  Do not silently run a
                    # host PHP binary and label it as a container plane.
                    return _types.SimpleNamespace(
                        returncode=1, stdout="", stderr="PHP probe plane unavailable: no container",
                    )
                # ``argv[0]`` is the trusted PHP binary.  The cli/exec one-shot
                # services set ``--entrypoint php``, so only the remaining
                # arguments are passed to Compose.
                if plane == "web":
                    command = ("exec", "-T", "wp", *tuple(argv))
                elif plane == "cli":
                    command = ("run", "--rm", "--no-deps", "--entrypoint", "php",
                               "wpcli", *tuple(argv)[1:])
                else:  # bounded exec plane: one-shot web service, no WP code.
                    command = ("run", "--rm", "--no-deps", "--entrypoint", "php",
                               "wp", *tuple(argv)[1:])
                return compose(*command, instance=instance, check=False,
                               capture=True, timeout=timeout)
            except subprocess.TimeoutExpired:
                return _types.SimpleNamespace(
                    returncode=124, stdout="", stderr="process timed out",
                )
            except (OSError, RuntimeError, ValueError) as exc:
                # ``run_probe`` turns a non-zero bounded result into a
                # structured failure; preserve only a short safe reason.
                return _types.SimpleNamespace(
                    returncode=1, stdout="", stderr=str(exc)[:4096],
                )

    return _Runner()


def php_extension_probe(instance: str, requirements: object, *,
                        timeout: float = 5):
    """Probe all available PHP execution planes for one running instance.

    The return value is ``{plane: ProbeResult}``, ready for
    :meth:`PhpExtensionService.verify`.  A missing container is represented as
    a failed/unavailable probe, never as a synthetic successful observation.
    """
    from sandbox.php_extensions.probe import (
        ProbeError, ProbeResult, probe_all_planes,
    )

    if not isinstance(instance, str) or not instance:
        raise ValueError("PHP extension probe instance is invalid")
    if _is_herd_instance(instance):
        return {
            plane: ProbeResult(
                False, plane,
                errors=(ProbeError(
                    "probe_unavailable",
                    "PHP extension probe plane unavailable for host-served instance",
                    plane=plane,
                ),),
            )
            for plane in _PHP_EXTENSION_PLANES
        }
    return probe_all_planes(
        {plane: _php_probe_runner(instance, plane) for plane in _PHP_EXTENSION_PLANES},
        requirements, timeout=timeout,
    )


def _canonical_php_extension_issue(issue: object) -> dict:
    """Reduce a resolver/probe issue to the public stable failure vocabulary."""
    raw = issue.to_dict() if hasattr(issue, "to_dict") else issue
    raw = raw if isinstance(raw, Mapping) else {}
    code = str(raw.get("code", "plane_drift"))
    aliases = {
        "missing_capability": "missing",
        "profile_required_missing": "missing",
        "profile_required_disabled": "missing",
    }
    code = aliases.get(code, code)
    if code not in _PHP_EXTENSION_FAILURE_CODES:
        code = "plane_drift"
    result = {"code": code, "message": _PHP_EXTENSION_ISSUE_MESSAGES[code]}
    for key in ("plane", "extension", "expected", "observed"):
        value = raw.get(key)
        if value is not None and _PHP_EXTENSION_SAFE_VALUE.fullmatch(str(value)):
            result[key] = str(value)
    return result


def _canonical_php_extension_issues(issues: object) -> list[dict]:
    rows: list[dict] = []
    seen: set[tuple[tuple[str, str], ...]] = set()
    for issue in issues or ():
        row = _canonical_php_extension_issue(issue)
        identity = tuple(sorted((key, str(value)) for key, value in row.items()
                                if key != "message"))
        if identity not in seen:
            seen.add(identity)
            rows.append(row)
    return rows


def _php_extension_build_receipt(inst_cfg: Mapping[str, object]) -> tuple[str | None, dict]:
    """Return only complete, allow-listed read-only build provenance."""
    digest = inst_cfg.get("php_extension_digest", inst_cfg.get("phpExtensionDigest"))
    if not isinstance(digest, str) or not _PHP_EXTENSION_DIGEST.fullmatch(digest.lower()):
        return None, {"state": "unavailable"}
    from sandbox.php_extensions.compose_builder import RECIPES, extension_cache_status

    receipt = extension_cache_status(digest.lower())
    receipt_state = receipt.get("state") if isinstance(receipt, Mapping) else None
    provenance = receipt.get("provenance") if isinstance(receipt, Mapping) else None
    if receipt_state != "ready" or not isinstance(provenance, Mapping):
        # Preserve the cache classifier for status consumers.  A missing or
        # explicitly discarded entry is materially different from a tampered
        # receipt, while malformed/legacy data remains the conservative stale
        # state used by older callers.  The values come from the pure cache
        # status helper and contain no paths or receipt contents.
        state = receipt_state
        if state not in {"missing", "discarded"}:
            state = "stale"
        return None, {"state": state}
    parent_digests = provenance.get("parent_digests")
    recipe_digest = provenance.get("recipe_catalog_digest")
    recipe_ids = provenance.get("recipe_ids")
    trusted_recipe_ids = {recipe.recipe_id for recipe in RECIPES.values()}
    complete = (
        provenance.get("digest") == digest.lower()
        and isinstance(recipe_digest, str)
        and _PHP_EXTENSION_DIGEST.fullmatch(recipe_digest.lower())
        and isinstance(parent_digests, Mapping)
        and set(parent_digests) == {"web", "wpcli"}
        and all(isinstance(value, str) and _PHP_EXTENSION_DIGEST.fullmatch(value.lower())
                for value in parent_digests.values())
        and isinstance(recipe_ids, list)
        and all(isinstance(value, str) and value in trusted_recipe_ids
                for value in recipe_ids)
    )
    if not complete:
        return None, {"state": "stale"}
    return digest.lower(), {
        "state": "ready",
        "recipe_catalog_digest": recipe_digest.lower(),
        "parent_digests": {role: str(parent_digests[role]).lower()
                           for role in ("web", "wpcli")},
        "recipe_ids": list(recipe_ids),
    }


def _php_observed_row(result) -> dict:
    """Reduce one ProbeResult to a secret-free status row."""
    observation = result.observation
    if observation is None:
        stderr = (getattr(result, "stderr", "") or "").lower()
        unavailable_markers = (
            "not running", "no such service", "no such container",
            "cannot connect", "connection refused", "container unavailable",
        )
        code = result.errors[0].code if result.errors else "probe_failed"
        state = ("unavailable" if code == "probe_unavailable"
                 or any(marker in stderr for marker in unavailable_markers)
                 else "error")
        return {"state": state, "issues": _canonical_php_extension_issues(result.errors)}
    rows = {}
    safe_dimensions = True
    for item in observation.extensions:
        if not _PHP_EXTENSION_SAFE_VALUE.fullmatch(item.name):
            safe_dimensions = False
            continue
        version = (item.version if item.version is None or
                   _PHP_EXTENSION_SAFE_VALUE.fullmatch(item.version) else None)
        if version is None and item.version is not None:
            safe_dimensions = False
        rows[item.name] = {"enabled": item.enabled, "version": version}
    php_version = (observation.php_version
                   if observation.php_version and
                   _PHP_EXTENSION_SAFE_VALUE.fullmatch(observation.php_version)
                   else None)
    sapi = (observation.sapi if observation.sapi and
            _PHP_EXTENSION_SAFE_VALUE.fullmatch(observation.sapi) else None)
    safe_dimensions = bool(safe_dimensions and php_version and sapi)
    result_row = {
        "state": "ready" if result.ok and safe_dimensions else "drift",
        "php_version": php_version,
        "sapi": sapi,
        "extensions": rows,
    }
    row_issues = list(result.errors)
    if not safe_dimensions:
        row_issues.append({"code": "plane_drift", "plane": result.plane})
    if row_issues:
        result_row["issues"] = _canonical_php_extension_issues(row_issues)
    return result_row


def php_extension_status(inst_cfg: dict, *, instance: str | None = None,
                         timeout: float = 5) -> dict | None:
    """Construct the single canonical, secret-free PHP-extension report."""
    requirements = inst_cfg.get("php_extensions", inst_cfg.get("phpExtensions"))
    if requirements is None:
        return None
    from sandbox.php_extensions.catalog import DEFAULT_CATALOG
    from sandbox.php_extensions.service import PhpExtensionService

    effective = _extension_plan_requirements(requirements)
    service = PhpExtensionService()
    resolution = service.resolve(effective)
    build_digest, provenance = _php_extension_build_receipt(inst_cfg)
    desired = {
        "profile": (resolution.profile if isinstance(resolution.profile, str) and
                    _PHP_EXTENSION_SAFE_VALUE.fullmatch(resolution.profile) else None),
        "catalog": {"revision": DEFAULT_CATALOG.schema_version,
                    "digest": resolution.catalog},
        "requirements": [dict(item) for item in resolution.requirements],
        "resolution_digest": resolution.digest,
    }
    if build_digest is not None:
        desired["build_digest"] = build_digest

    probes = None
    verification = None
    if instance is not None and resolution.ok:
        probes = php_extension_probe(instance, effective, timeout=timeout)
        verification = service.verify(effective, probes)
    observed = {
        plane: (_php_observed_row(probes[plane]) if probes is not None
                else {"state": "unavailable", "issues": [{
                    "code": "plane_drift",
                    "message": _PHP_EXTENSION_ISSUE_MESSAGES["plane_drift"],
                    "plane": plane,
                }]})
        for plane in _PHP_EXTENSION_PLANES
    }
    fresh = bool(probes) and all(result.observation is not None
                                 for result in probes.values())
    raw_issues = list(resolution.issues)
    if verification is not None:
        raw_issues.extend(verification.errors)
        # Observation-only recipes are valid assertions. They become an
        # unsupported-provisioning failure only when the fresh probe proves
        # the requested extension is absent.
        missing = {error.extension for error in verification.errors
                   if error.code == "missing" and error.extension}
        for name in sorted(missing):
            try:
                recipe = DEFAULT_CATALOG.recipe(name)
            except Exception:
                continue
            if not recipe.provisionable:
                raw_issues.append({"code": "unsupported_provisioning",
                                   "extension": name})
    elif not resolution.issues:
        raw_issues.extend({"code": "plane_drift", "plane": plane}
                          for plane in _PHP_EXTENSION_PLANES)
    for row in observed.values():
        raw_issues.extend(row.get("issues", ()))
    issues = _canonical_php_extension_issues(raw_issues)
    unavailable = any(row["state"] in {"unavailable", "error"}
                      for row in observed.values())
    report_ok = (resolution.ok and verification is not None and verification.ok
                 and all(row["state"] == "ready" for row in observed.values()))
    readiness = ("ready" if report_ok else
                 "blocked" if not resolution.ok else
                 "unavailable" if unavailable else "blocked")
    drift_state = "ready" if report_ok else ("unknown" if unavailable else "drift")
    report = {
        "ok": report_ok,
        "exit_code": 0 if report_ok else 1,
        "desired": desired,
        "provenance": provenance,
        "observed": observed,
        "readiness": {"state": readiness},
        "staleness": {
            "state": "fresh" if fresh else "stale",
            "reason": ("all_four_planes_observed" if fresh
                       else "one_or_more_planes_unavailable"),
        },
        "drift": {"state": drift_state},
        "issues": issues,
    }
    from sandbox.services.redaction import redact_structure

    public = redact_structure(report)
    if isinstance(public, Mapping):
        return dict(public)
    return {
        "ok": False,
        "exit_code": 1,
        "desired": {},
        "provenance": {"state": "unavailable"},
        "observed": {plane: {"state": "unavailable"}
                     for plane in _PHP_EXTENSION_PLANES},
        "readiness": {"state": "unavailable"},
        "staleness": {"state": "stale", "reason": "redaction_failed"},
        "drift": {"state": "unknown"},
        "issues": [{"code": "plane_drift",
                    "message": _PHP_EXTENSION_ISSUE_MESSAGES["plane_drift"]}],
    }


def _instance_web_image(server: str, inst_cfg: dict) -> str:
    parent = _web_image(
        server, inst_cfg.get("php_version"), inst_cfg.get("wp_version"),
        inst_cfg.get("wordpress_image"),
    )
    plan = _instance_extension_plan(inst_cfg, server)
    return plan.web.image if plan else parent


def _instance_wpcli_image(inst_cfg: dict) -> str:
    parent = inst_cfg["wpcli_image"]
    plan = _instance_extension_plan(inst_cfg, inst_cfg.get("server", "nginx"))
    return plan.wpcli.image if plan else parent


def _cli_image(php=None) -> str:
    """The wp-cli helper image. Matches the pinned PHP so composer + phpunit
    (which run in the wpcli container) execute under the project's PHP."""
    return f"wordpress:cli-php{php}" if php else "wordpress:cli"


def _compose_no_follow_logs(instance: str, tail: int = 200) -> None:
    """Print the last `tail` lines of wp+db logs WITHOUT -f (cmd_logs follows
    forever, which would hang a web job). Prints to current stdout (captured
    by the job stream)."""
    compose("logs", "--no-color", f"--tail={tail}", "wp", "db",
            instance=instance, check=False)
