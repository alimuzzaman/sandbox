"""WordPress sign-in for a stack this server records (decision 0011).

The owner panel's "WordPress admin" button and ``sb host login-url --here``
both come here. Sign-in reads three things only: the stack record, the
``autologin`` block of its rendered manifest, and the running container of
that block's service. It never reads Git, compose-file commits, release or
loader versions, share rows, leases or the share window. Those guard applies
and share links; none of them says whether WordPress can log a user in, and
each one broke sign-in after an unrelated deploy.

Every sign-in runs two ``docker exec`` calls in the WordPress container. The
first loads no WordPress code: it writes the current mu-plugin when the file
is missing or differs, and reads who owns the WordPress directory. The second
runs as that owner, loads WordPress and registers one SHA-256 token hash for
the declared user, so code from the site never runs as container root.
WordPress keeps only the hash, burns it on first use and drops it at expiry.
The token is made by the caller and never reaches argv, logs, audit rows, job
output or files.

The owner panel also needs ``share.agent_mint: true`` in the rendered
manifest, because any Tailnet device can reach the panel. ``login-url`` does
not: its authority is the controller's own login to this server.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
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
_OWNER = re.compile(r"sandbox-sign-in-owner (\d{1,10}):(\d{1,10})")
_HASH = re.compile(r"[0-9a-f]{64}")
_CONTAINER = re.compile(r"[0-9a-f]{64}")
_MAX_CONTAINERS = 4

STACK_UNKNOWN = "sign_in_stack_unknown"
MANIFEST_UNAVAILABLE = "sign_in_manifest_unavailable"
NOT_DECLARED = "sign_in_not_declared"
NOT_ENABLED = "sign_in_not_enabled"
PRIVATE = "sign_in_private_route"
NOT_RUNNING = "sign_in_wordpress_not_running"
DOCKER_UNAVAILABLE = "sign_in_docker_unavailable"
WORDPRESS_FAILED = "sign_in_wordpress_failed"
INVALID = "sign_in_invalid"
OWNER_MISMATCH = "sign_in_owner_mismatch"
OWNER_ROOT = "sign_in_wordpress_owner_root"

# Exit codes of the PHP program below.
_EXIT_REASONS = {
    71: "wp-load.php was not found above the autologin path",
    72: "the autologin mu-plugin did not load",
    74: "the mu-plugins directory could not be created",
    75: "the autologin mu-plugin could not be written",
    76: "the autologin mu-plugin was not received",
    77: "the autologin path or its directory is a symbolic link or not a file",
    78: "the owner of the WordPress directory could not be read",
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
    agent_mint: bool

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
                private=isinstance(share, dict) and share.get("private") is True,
                agent_mint=isinstance(share, dict) and share.get("agent_mint") is True)


def private_refusal(site: Site) -> SignInError | None:
    """A stack behind a private share gate: its primary hostname answers only gate sessions."""
    if site.private:
        return SignInError(PRIVATE, "WordPress is behind a private gate, so a sign-in link to its "
                           "primary hostname cannot open; use the stack's share link")
    return None


def panel_refusal(site: Site) -> SignInError | None:
    """Why the owner panel may not sign in to ``site``; ``None`` when it may."""
    if not site.agent_mint:
        return SignInError(NOT_ENABLED, f"stack {site.slug} does not allow panel sign-in; set "
                           "share.agent_mint: true in its template and reapply, or use sb host login-url")
    return private_refusal(site)


def running_containers(compose_project: str, service: str, *, env: dict, run=subprocess.run) -> list[str]:
    """Full ids of one Compose service's running, non one-off containers, found by labels.

    Needs no compose file, env file or apply record, so a re-lay or migrate
    cannot break it. A failed or unreadable ``docker ps`` refuses.
    """
    try:
        result = run(["docker", "ps", "--no-trunc", "--format", "{{.ID}}",
                      "--filter", f"label=com.docker.compose.project={compose_project}",
                      "--filter", f"label=com.docker.compose.service={service}",
                      "--filter", "label=com.docker.compose.oneoff=False"],
                     env=env, capture_output=True, text=True, timeout=20, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise SignInError(DOCKER_UNAVAILABLE, f"docker could not list containers ({type(exc).__name__})") from None
    ids = (result.stdout or "").split()
    if result.returncode or any(not _CONTAINER.fullmatch(ident) for ident in ids):
        raise SignInError(DOCKER_UNAVAILABLE, "docker could not list containers (exit "
                          f"{result.returncode}): {_tail(result.stderr)}")
    return sorted(ids)


def service_containers(compose_project: str, service: str, *, env: dict,
                       run=subprocess.run) -> list[tuple[str, str]]:
    """``[(full id, state)]`` of one Compose service's non one-off containers, in any state."""
    try:
        result = run(["docker", "ps", "-a", "--no-trunc", "--format", "{{.ID}} {{.State}}",
                      "--filter", f"label=com.docker.compose.project={compose_project}",
                      "--filter", f"label=com.docker.compose.service={service}",
                      "--filter", "label=com.docker.compose.oneoff=False"],
                     env=env, capture_output=True, text=True, timeout=20, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise SignInError(DOCKER_UNAVAILABLE, f"docker could not list containers ({type(exc).__name__})") from None
    rows = [tuple(line.split(" ")) for line in (result.stdout or "").splitlines() if line.strip()]
    if (result.returncode or len(rows) > 8
            or any(len(row) != 2 or not _CONTAINER.fullmatch(row[0]) or not re.fullmatch(r"[a-z]{1,16}", row[1])
                   for row in rows)):
        raise SignInError(DOCKER_UNAVAILABLE, "docker could not list containers (exit "
                          f"{result.returncode}): {_tail(result.stderr)}")
    return sorted(rows)


def container_command(container: str, *, env: dict, run=subprocess.run) -> object:
    """A container's command (``Config.Cmd``) as Docker reports it; None when it is not JSON.

    A Docker failure refuses, so a slow daemon is never mistaken for another version.
    """
    if not _CONTAINER.fullmatch(container):
        return None
    try:
        result = run(["docker", "inspect", "--type", "container", "--format", "{{json .Config.Cmd}}", container],
                     env=env, capture_output=True, text=True, timeout=20, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise SignInError(DOCKER_UNAVAILABLE, f"docker could not inspect the container ({type(exc).__name__})") from None
    if result.returncode:
        raise SignInError(DOCKER_UNAVAILABLE, "docker could not inspect the container (exit "
                          f"{result.returncode}): {_tail(result.stderr)}")
    if len(result.stdout or "") > 2 * 1048576:
        return None
    try:
        return json.loads(result.stdout)
    except ValueError:
        return None


def _containers(site: Site, env: dict, run) -> list[str]:
    ids = running_containers(site.compose_project, site.service, env=env, run=run)
    if not ids:
        raise SignInError(NOT_RUNNING, f"the {site.service} container of stack {site.slug} is not "
                          "running; start or reapply the stack, then sign in again")
    if len(ids) > _MAX_CONTAINERS:
        raise SignInError(WORDPRESS_FAILED, f"stack {site.slug} runs {len(ids)} {site.service} containers")
    return ids


def _tail(text: str | None) -> str:
    """The last line of an error, without anything shaped like a token hash."""
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    return re.sub(r"[0-9a-fA-F]{32,}", "<hash>", lines[-1] if lines else "no output")[:240]


def install_program(site: Site) -> str:
    """PHP that loads no WordPress code: refresh the plugin from stdin, print the docroot owner.

    It runs as the container's default user, often root, in a directory the
    web user can write. So it refuses symbolic links and writes through a new
    file with a random name, opened with O_EXCL, then renames it into place.
    """
    from sandbox.hosting.autologin import _php_literal
    return ("$bytes=stream_get_contents(STDIN); if (!is_string($bytes) || $bytes==='') exit(76); "
            f"$t={_php_literal(site.container_path)}; $d=dirname($t); umask(0022); "
            "if (is_link($d) || is_link($t)) exit(77); "
            "if (!is_dir($d) && !@mkdir($d,0755,true)) exit(74); "
            "if (is_link($d) || !is_dir($d) || (file_exists($t) && !is_file($t))) exit(77); "
            "if (!is_file($t) || @file_get_contents($t)!==$bytes) { "
            "$tmp=$d.'/.sandbox-autologin-'.bin2hex(random_bytes(12)).'.tmp'; "
            "$h=@fopen($tmp,'x'); if ($h===false) exit(75); "
            "$ok=@fwrite($h,$bytes)===strlen($bytes); $ok=@fclose($h) && $ok; "
            "if (!$ok || !@rename($tmp,$t)) { @unlink($tmp); exit(75); } } "
            "$w=$d; while (!is_file($w.'/wp-load.php')) { $p=dirname($w); if ($p===$w) exit(71); $w=$p; } "
            "clearstatcache(); $s=@stat($w); if ($s===false) exit(78); "
            "echo 'sandbox-sign-in-owner '.$s['uid'].':'.$s['gid'];")


def register_program(site: Site, token_hash: str, issued_at: int, expires_at: int) -> str:
    """PHP that loads WordPress and registers the hash; it runs as the docroot owner."""
    from sandbox.hosting.autologin import _php_literal, register_script
    return (register_script(site.container_path, token_hash, site.user, issued_at, expires_at)
            + f" echo {_php_literal(_DONE)};")


def _php(site: Site, argv: list[str], stdin: bytes | None, env: dict, run) -> str:
    """Run one exec; return its stdout, or refuse with the program's exit reason."""
    try:
        result = run(argv, input=stdin if stdin is not None else b"", env=env, capture_output=True,
                     timeout=EXEC_TIMEOUT_SECONDS, check=False)
    except subprocess.TimeoutExpired:
        raise SignInError(WORDPRESS_FAILED, f"WordPress in stack {site.slug} did not answer within "
                          f"{EXEC_TIMEOUT_SECONDS} seconds; it may still register the sign-in, but "
                          "its link was discarded") from None
    except (OSError, subprocess.SubprocessError) as exc:
        raise SignInError(DOCKER_UNAVAILABLE, f"docker exec failed ({type(exc).__name__})") from None
    stdout = (result.stdout or b"").decode("utf-8", "replace")
    if result.returncode:
        stderr = (result.stderr or b"").decode("utf-8", "replace")
        reason = _EXIT_REASONS.get(result.returncode) or _tail(stderr or stdout)
        raise SignInError(WORDPRESS_FAILED, f"WordPress in stack {site.slug} refused the sign-in "
                          f"(exit {result.returncode}): {reason}")
    return stdout


def issue(site: Site, token_hash: str, *, ttl_seconds: int, env: dict, run=None) -> dict:
    """Install ``token_hash`` in the site; returns the link base without the token."""
    from sandbox.hosting.autologin import render_plugin
    run = run or subprocess.run
    if not isinstance(token_hash, str) or not _HASH.fullmatch(token_hash):
        raise SignInError(INVALID, "the sign-in hash must be SHA-256 hex")
    if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int) or not 60 <= ttl_seconds <= 3600:
        raise SignInError(INVALID, "the sign-in lifetime must be 60 to 3600 seconds")
    plugin = render_plugin().encode()
    php = ["php", "-d", f"memory_limit={MEMORY_LIMIT}", "-r"]
    for container in _containers(site, env, run):
        # -n: no php.ini or scan directory, so nothing site-writable runs before the program.
        stdout = _php(site, ["docker", "exec", "-i", container, "php", "-n", "-r", install_program(site)],
                      plugin, env, run)
        owner = _OWNER.fullmatch(stdout.strip().rsplit("\n", 1)[-1].strip())
        if owner is None:
            raise SignInError(WORDPRESS_FAILED, f"stack {site.slug} did not report its WordPress owner: "
                              f"{_tail(stdout)}")
        if owner[1] == "0":
            raise SignInError(OWNER_ROOT, f"the WordPress directory of stack {site.slug} is owned by root; "
                              "sign-in does not run WordPress as root. Give it to the web server's user, "
                              "then sign in again")
        issued_at = int(time.time())
        expires_at = issued_at + ttl_seconds
        stdout = _php(site, ["docker", "exec", "--user", f"{owner[1]}:{owner[2]}", container, *php,
                             register_program(site, token_hash, issued_at, expires_at)], None, env, run)
        if not stdout.rstrip().endswith(_DONE):
            # wp_die() can exit 0 without registering anything.
            raise SignInError(WORDPRESS_FAILED, f"WordPress in stack {site.slug} refused the sign-in "
                              f"(exit 0): {_tail(stdout)}")
    return {"login_base": site.login_base, "expires_at": expires_at, "one_time": True, "user": site.user}


def ssh_runner(entry: dict):
    """``subprocess.run`` for :func:`issue`, run on ``entry`` over SSH.

    A stack a controller applied runs on a remote this controller reaches over
    SSH; the same reads and execs run there as that remote's login user, the
    one its applies use for docker.
    """
    import shlex
    import sandbox.core._remote as remote

    def run(argv, *, input=None, env=None, capture_output=True, text=False, timeout=None, check=False):
        try:
            return remote.ssh_process(entry, shlex.join(argv), input_data=input,
                                      timeout=timeout or EXEC_TIMEOUT_SECONDS)
        except ValueError as exc:
            # A registration SSH cannot use (a joined remote off Tailscale, a malformed
            # address): the same refusal as a docker that cannot be reached.
            raise OSError(str(exc)) from None
    return run


def controller_sign_in(site: Site, entry: dict, *, ttl_seconds: int | None = None, run=None) -> dict:
    """Mint for a stack this controller applied; the token stays in this process."""
    token = secrets.token_urlsafe(32)
    result = issue(site, hashlib.sha256(token.encode()).hexdigest(),
                   ttl_seconds=site.ttl_seconds if ttl_seconds is None else ttl_seconds,
                   env={}, run=run or ssh_runner(entry))
    return {"url": f"{result.pop('login_base')}#{token}", **result}


def owner_env(owner=None) -> dict:
    """The installed owner's process environment, as every server-side docker call uses."""
    from sandbox.application.server_cli import owner_environment, read_current_server_owner
    return owner_environment(read_current_server_owner() if owner is None else owner)


def panel_sign_in(remote_name: str, slug: str) -> dict:
    """The panel button: mint here, keep the token in this response only."""
    from sandbox.application.server_cli import read_current_server_owner
    from sandbox.hosting.server_login_url import _require_this_host
    _require_this_host(remote_name, command="sign-in")
    site = resolve(remote_name, name=slug)
    refusal = panel_refusal(site)
    if refusal is not None:
        raise refusal
    owner = read_current_server_owner()
    if owner.uid != os.geteuid():
        # A panel started under another account must not drive docker as the owner.
        raise SignInError(OWNER_MISMATCH, "this panel does not run as the Sandbox server owner")
    token = secrets.token_urlsafe(32)
    result = issue(site, hashlib.sha256(token.encode()).hexdigest(),
                   ttl_seconds=PANEL_TTL_SECONDS, env=owner_env(owner))
    return {"url": f"{result.pop('login_base')}#{token}", **result}
