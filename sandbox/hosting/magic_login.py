"""WordPress sign-in for a stack this server records (decision 0009).

The owner panel's "WordPress admin" button and ``sb host login-url --here``
both come here. Sign-in reads three things only: the stack record, the
``autologin`` block of its rendered manifest, and the running container of
that block's service. It never reads Git, compose-file commits, release or
loader versions, share rows, leases or the share window. Those guard applies
and share links; none of them says whether WordPress can log a user in, and
each one broke sign-in after an unrelated deploy.

Every sign-in runs one ``docker exec`` in the WordPress container. It writes
the current mu-plugin when the file is missing or differs, then registers one
SHA-256 token hash for the declared user. WordPress keeps only the hash, burns
it on first use and drops it at expiry. The token is made by the caller and
never reaches argv, logs, audit rows, job output or files.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import re
import secrets
import subprocess
import time
from pathlib import Path

import sandbox.core._hosting as hosting
from sandbox.core._hosting import HostingRefusal

PANEL_TTL_SECONDS = 120
MEMORY_LIMIT = "1024M"
EXEC_TIMEOUT_SECONDS = 90
_DONE = "sandbox-sign-in-registered"
_HASH = re.compile(r"[0-9a-f]{64}")
_CONTAINER = re.compile(r"[0-9a-f]{64}")
_MAX_CONTAINERS = 4

STACK_UNKNOWN = "sign_in_stack_unknown"
MANIFEST_UNAVAILABLE = "sign_in_manifest_unavailable"
NOT_DECLARED = "sign_in_not_declared"
PRIVATE = "sign_in_private_route"
NOT_RUNNING = "sign_in_wordpress_not_running"
DOCKER_UNAVAILABLE = "sign_in_docker_unavailable"
WORDPRESS_FAILED = "sign_in_wordpress_failed"
INVALID = "sign_in_invalid"

# Exit codes of the PHP program below.
_EXIT_REASONS = {
    71: "wp-load.php was not found above the autologin path",
    72: "the autologin mu-plugin did not load",
    74: "the mu-plugins directory could not be created",
    75: "the autologin mu-plugin could not be written",
    76: "the autologin mu-plugin was not received",
}


class SignInError(HostingRefusal):
    """A sign-in refusal with a stable ``code`` and a plain message."""


@dataclass(frozen=True)
class Site:
    remote: str
    slug: str
    project: str
    environment: str
    hostname: str
    user: str
    service: str
    container_path: str
    request_path: str
    ttl_seconds: int
    private: bool

    @property
    def compose_project(self) -> str:
        return hosting.compose_project_name({"project": self.project, "environment": self.environment})

    @property
    def login_base(self) -> str:
        return f"https://{self.hostname}{self.request_path}?sandbox_autologin=1"


def resolve(remote_name: str, *, name: str | None = None, target: str | None = None,
            environment: str | None = None, registry: dict | None = None) -> Site:
    """The stack's WordPress from its record and rendered manifest; nothing else.

    A stack this server does not record for ``remote_name`` is not found.
    """
    from sandbox.hosting import stack_registry, stack_template, target_resolution
    if bool(name) == bool(target):
        raise SignInError(INVALID, "pass exactly one of --name or --target")
    registry = stack_registry.read() if registry is None else registry
    try:
        if name:
            record = target_resolution._stack_record(registry, remote_name, slug=name)
        else:
            project, env = target_resolution.parse_target(target)
            record = target_resolution._stack_record(registry, remote_name, project=project,
                                                     environment=env)
    except HostingRefusal:
        record = None
    label = name or target
    if record is None:
        raise SignInError(STACK_UNKNOWN, f"no stack {label} is recorded on this server for {remote_name}")
    slug, project, env = str(record["slug"]), record.get("project"), record.get("environment")
    if environment is not None and environment != env:
        raise SignInError(STACK_UNKNOWN, f"stack {slug} has no environment {environment}")
    manifest_path = stack_registry.stack_dir(slug) / stack_template.MANIFEST_NAME
    if Path(record.get("manifest") or manifest_path).resolve() != manifest_path.resolve():
        raise SignInError(MANIFEST_UNAVAILABLE, f"stack {slug} records a manifest outside its directory")
    try:
        hosting.ensure_pyyaml()
        import yaml
        manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
        raw = manifest["environments"][env]
        if manifest.get("project") != project or not isinstance(raw, dict):
            raise ValueError("manifest identity")
        autologin = hosting._autologin(raw)
        if autologin is None:
            raise SignInError(NOT_DECLARED, f"stack {slug} declares no WordPress autologin; add an "
                              "autologin block (user, service, container_path, request_path) and reapply")
        hostname = hosting.normalize_hostname(str((raw.get("host") or {}).get("primary") or ""),
                                              wildcard=False)
        service = autologin["service"] or str((raw.get("compose") or {}).get("service") or "")
        if not hosting._SERVICE_RE.fullmatch(service):
            raise ValueError("service")
    except SignInError:
        raise
    except Exception as exc:  # noqa: BLE001 - one plain refusal; the detail names the field
        raise SignInError(MANIFEST_UNAVAILABLE, f"the rendered manifest of stack {slug} cannot be read "
                          f"({type(exc).__name__}); re-run its stack up") from None
    share = raw.get("share")
    return Site(remote=remote_name, slug=slug, project=project, environment=env, hostname=hostname,
                user=autologin["user"], service=service, container_path=autologin["container_path"],
                request_path=autologin["request_path"], ttl_seconds=autologin["ttl_seconds"],
                private=isinstance(share, dict) and share.get("private") is True)


def _containers(site: Site, env: dict, run) -> list[str]:
    try:
        result = run(["docker", "ps", "--no-trunc", "--format", "{{.ID}}",
                      "--filter", f"label=com.docker.compose.project={site.compose_project}",
                      "--filter", f"label=com.docker.compose.service={site.service}",
                      "--filter", "label=com.docker.compose.oneoff=False"],
                     env=env, capture_output=True, text=True, timeout=20, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise SignInError(DOCKER_UNAVAILABLE, f"docker could not list containers ({type(exc).__name__})") from None
    ids = (result.stdout or "").split()
    if result.returncode or any(not _CONTAINER.fullmatch(ident) for ident in ids):
        raise SignInError(DOCKER_UNAVAILABLE, "docker could not list containers (exit "
                          f"{result.returncode}): {_tail(result.stderr)}")
    if not ids:
        raise SignInError(NOT_RUNNING, f"the {site.service} container of stack {site.slug} is not "
                          "running; start or reapply the stack, then sign in again")
    if len(ids) > _MAX_CONTAINERS:
        raise SignInError(WORDPRESS_FAILED, f"stack {site.slug} runs {len(ids)} {site.service} containers")
    return sorted(ids)


def _tail(text: str | None) -> str:
    """The last line of an error, without anything shaped like a token hash."""
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    return re.sub(r"[0-9a-fA-F]{32,}", "<hash>", lines[-1] if lines else "no output")[:240]


def program(site: Site, token_hash: str, issued_at: int, expires_at: int) -> str:
    """PHP for one exec: refresh the plugin from stdin, then register the hash."""
    from sandbox.hosting.autologin import _php_literal, register_script
    return ("$bytes=stream_get_contents(STDIN); if (!is_string($bytes) || $bytes==='') exit(76); "
            f"$t={_php_literal(site.container_path)}; $d=dirname($t); umask(0022); "
            "if (!is_dir($d) && !@mkdir($d,0755,true)) exit(74); "
            "if (!is_file($t) || @file_get_contents($t)!==$bytes) { "
            "$tmp=$t.'.tmp.'.getmypid(); "
            "if (@file_put_contents($tmp,$bytes)!==strlen($bytes) || !@chmod($tmp,0644) || !@rename($tmp,$t)) "
            "{ @unlink($tmp); exit(75); } } "
            + register_script(site.container_path, token_hash, site.user, issued_at, expires_at)
            + f" echo {_php_literal(_DONE)};")


def issue(site: Site, token_hash: str, *, ttl_seconds: int, env: dict, run=None) -> dict:
    """Install ``token_hash`` in the site; returns the link base without the token."""
    from sandbox.hosting.autologin import render_plugin
    run = run or subprocess.run
    if not isinstance(token_hash, str) or not _HASH.fullmatch(token_hash):
        raise SignInError(INVALID, "the sign-in hash must be SHA-256 hex")
    if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int) or not 60 <= ttl_seconds <= 3600:
        raise SignInError(INVALID, "the sign-in lifetime must be 60 to 3600 seconds")
    plugin = render_plugin().encode()
    for container in _containers(site, env, run):
        issued_at = int(time.time())
        expires_at = issued_at + ttl_seconds
        argv = ["docker", "exec", "-i", container, "php", "-d", f"memory_limit={MEMORY_LIMIT}",
                "-r", program(site, token_hash, issued_at, expires_at)]
        try:
            result = run(argv, input=plugin, env=env, capture_output=True,
                         timeout=EXEC_TIMEOUT_SECONDS, check=False)
        except subprocess.TimeoutExpired:
            raise SignInError(WORDPRESS_FAILED, f"WordPress in stack {site.slug} did not answer within "
                              f"{EXEC_TIMEOUT_SECONDS} seconds") from None
        except (OSError, subprocess.SubprocessError) as exc:
            raise SignInError(DOCKER_UNAVAILABLE, f"docker exec failed ({type(exc).__name__})") from None
        stdout = (result.stdout or b"").decode("utf-8", "replace")
        stderr = (result.stderr or b"").decode("utf-8", "replace")
        if result.returncode or not stdout.rstrip().endswith(_DONE):
            reason = _EXIT_REASONS.get(result.returncode) or _tail(stderr or stdout)
            raise SignInError(WORDPRESS_FAILED, f"WordPress in stack {site.slug} refused the sign-in "
                              f"(exit {result.returncode}): {reason}")
    return {"login_base": site.login_base, "expires_at": expires_at, "one_time": True, "user": site.user}


def owner_env(owner=None) -> dict:
    """The installed owner's process environment, as every server-side docker call uses."""
    from sandbox.application.server_cli import owner_environment, read_current_server_owner
    return owner_environment(read_current_server_owner() if owner is None else owner)


def panel_sign_in(remote_name: str, slug: str) -> dict:
    """The panel button: mint here, keep the token in this response only."""
    from sandbox.hosting.server_login_url import _require_this_host
    _require_this_host(remote_name, command="sign-in")
    site = resolve(remote_name, name=slug)
    if site.private:
        raise SignInError(PRIVATE, "WordPress is behind a private gate; use the stack's share link")
    token = secrets.token_urlsafe(32)
    result = issue(site, hashlib.sha256(token.encode()).hexdigest(),
                   ttl_seconds=PANEL_TTL_SECONDS, env=owner_env())
    return {"url": f"{result.pop('login_base')}#{token}", **result}
