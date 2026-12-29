"""Controller stack-share effects bound to physical leases and immutable services.

The enclosing caller owns its local recovery effect locks first. The physical
lease is taken under this controller's stable owner id, as `sb host apply` and
`destroy` take it: a lease left by a lost transport, a failed release or a
killed process is taken over by this controller's next share or apply instead of
blocking the target for ever. Other controllers stay excluded. A remote command
that returned non-zero has ended, so it settles the target like a success.

Only create binds services and holds the lease. List and revoke use ``locate``:
the target's gate and WordPress containers found by Compose labels, with no
lease, compose files or applied-policy check, so an apply, migrate, restart or
re-lay never blocks them. Revoke is idempotent and the gate keeps links and
sessions on a tmpfs, so a replaced gate simply no longer knows the link.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
import json
import posixpath
import re
import shlex

from sandbox.hosting import login_service as login, target_lease
from sandbox.hosting.owner_share_record import digest, target_digest
from sandbox.hosting.share import ShareRefusal
from sandbox.hosting.share import attempts as ledger


@dataclass
class Ownership:
    leases: list = field(default_factory=list)
    uncertain: set = field(default_factory=set)

    def effect(self, target, entry, command, *, payload=None):
        from sandbox.commands.hosting import HostRemoteCommandFailed, _remote_checked
        if not any(key == target and remote == entry for key, remote, _ in self.leases):
            raise ShareRefusal("share_target_busy", "physical target ownership is required")
        if target in self.uncertain:
            raise ShareRefusal("share_effect_unknown", "the original target operation has not settled")
        self.uncertain.add(target)
        try:
            result = _remote_checked(entry, command, timeout=60,
                                     **({"input_data": payload} if payload is not None else {}))
        except HostRemoteCommandFailed:
            # A non-zero exit is a completed command, not a lost transport.
            self.uncertain.discard(target)
            raise
        # Returning from the original transport proves it stopped; parsing its
        # result may still fail. Any transport exception retains physical ownership.
        self.uncertain.discard(target)
        return result


@contextmanager
def hold(targets):
    """Acquire the actual apply protocol, in stable unique target order."""
    from sandbox.core import _remote as remote
    from sandbox.commands.hosting import _controller_lease_owner
    owner = _controller_lease_owner()
    held = Ownership()
    try:
        for target in sorted(set(targets)):
            entry = remote.get_remote(target.remote)
            if not entry or not entry.get("provisioned"):
                raise ShareRefusal("share_runtime_unknown", "original remote is unavailable")
            path = target_lease.lease_path(remote.resolve_sandbox_home(entry), target.project, target.environment)
            try:
                lease = target_lease.acquire(
                    lambda command: remote.ssh_run(entry, command, timeout=60), path, owner)
            except (target_lease.LeaseHeld, target_lease.LeaseUnavailable):
                raise ShareRefusal("share_target_busy", "physical apply ownership is unavailable") from None
            held.leases.append((target, entry, lease))
        yield held
    finally:
        for target, entry, lease in reversed(held.leases):
            if target not in held.uncertain:
                target_lease.release(lambda command: remote.ssh_run(entry, command, timeout=60), lease)


@dataclass(frozen=True)
class Services:
    identity: ledger.RuntimeIdentity
    gate: str
    wordpress: str | None


@dataclass(frozen=True)
class WordPressService:
    service: str
    container_path: str


@dataclass(frozen=True)
class BoundRuntime:
    target: ledger.Target
    entry: dict
    cleanup: ledger.CleanupDescriptor
    services: Services
    ownership: Ownership
    wordpress: ledger.WordPressCleanup | WordPressService | None = None

    def require_current(self):
        from sandbox.hosting.share.fanout import inspect_services
        if inspect_services(self.entry, self.cleanup.compose, self.wordpress) != self.services:
            raise ShareRefusal("share_target_changed", "original services changed during sharing")

    def manage(self, verb, name, *extra, payload=None, on_completed=None):
        # Reuse the public validator for the fixed verb/id contract; never run
        # its Compose service-name command after binding immutable services.
        login.site_command("unused", verb, name, *extra)
        self.require_current()
        command = shlex.join(["docker", "exec", "-i", self.services.gate, "python3", "-c",
                              login._LOADER, login._runtime_source(), "site", verb, name, *extra])
        if verb in ("mint", "revoke"):
            output = self.ownership.effect(self.target, self.entry, command, payload=payload)
        else:
            from sandbox.commands.hosting import _remote_checked
            output = _remote_checked(self.entry, command, timeout=60)
        if on_completed is not None:
            on_completed()
        return login.parse_site_reply(output)

    def require_applied(self, found, name):
        """Local declarations select intent; the running gate must prove parity."""
        from sandbox.commands.hosting import _remote_checked
        from sandbox.hosting.share.fanout import CAPABILITIES
        declaration = found.validated["login_service"]
        if declaration.get("share", {}).get("agent_mint") is not True:
            raise ShareRefusal("agent_mint_not_enabled", "current applied sharing opt-in is required")
        raw = _remote_checked(self.entry, shlex.join([
            "docker", "inspect", "--format", "{{json .Config.Cmd}}", self.services.gate]), timeout=15)
        if (not isinstance(raw, str) or len(raw) > 1048576
                or json.loads(raw) != ["python3", "-c", login._LOADER, login._runtime_source()]):
            raise ShareRefusal("share_protocol_unsupported", "the running gate source must match this controller")
        reply = self.manage("capabilities", name)
        expected = login.runtime_config(declaration, target_digest=target_digest(found.validated))
        if (not (CAPABILITIES | {"owner-panel-gate-v1"}).issubset(set(reply.get("capabilities", [])))
                or reply.get("config_digest") != digest(expected)
                or reply.get("panel_access_digest") != expected["panel_access_digest"]
                or reply.get("panel_target_digest") != expected["panel_target_digest"]):
            raise ShareRefusal("share_applied_policy_changed", "apply the selected sharing policy before issuing links")
        self.require_current()

    def install_wordpress(self, wordpress, expires_at):
        from sandbox.hosting.share import stack_page
        if self.cleanup.wordpress is None or self.services.wordpress is None:
            raise ShareRefusal("share_runtime_unknown", "original WordPress service is unavailable")
        expected = self.cleanup.wordpress
        if (wordpress["kid"] != expected.key_id or expires_at != expected.expires_at
                or wordpress["container_path"] != expected.container_path
                or wordpress["service"] != expected.service):
            raise ShareRefusal("share_target_changed", "WordPress cleanup identity changed")
        script, plugin = stack_page.wordpress_key_install(wordpress, expires_at)
        self.require_current()
        self.ownership.effect(self.target, self.entry, shlex.join([
            "docker", "exec", "-i", self.services.wordpress, "sh", "-c", script]), payload=plugin)


def bind(target, entry, cleanup, ownership):
    from sandbox.core import _remote as remote, _hosting as hosting
    from sandbox.hosting.share.fanout import inspect_services
    if not any(key == target and registered == entry for key, registered, _ in ownership.leases):
        raise ShareRefusal("share_target_busy", "physical target ownership is required")
    home = remote.resolve_sandbox_home(entry)
    runtime = f"{home}/runtime/hosts/{target.project}/{target.environment}"
    if (cleanup.compose.project_name != hosting.compose_project_name(
            {"project": target.project, "environment": target.environment})
            or cleanup.compose.override_path != runtime + "/compose.override.yml"
            or cleanup.compose.env_path != runtime + "/environment.env"
            or any(not path.startswith(f"{home}/deploy-src/hosts/{target.project}/")
                   for path in cleanup.compose.files)):
        raise ShareRefusal("share_runtime_unknown", "saved cleanup paths do not match the registered target")
    services = inspect_services(entry, cleanup.compose, cleanup.wordpress)
    if services.identity != cleanup.identity:
        raise ShareRefusal("share_runtime_unknown", "original service identity is unproven")
    return BoundRuntime(target, entry, cleanup, services, ownership, cleanup.wordpress)


@dataclass(frozen=True)
class LocatedRuntime:
    """A target's running gate and WordPress containers, found by labels: list and revoke only.

    ``gate`` is the one running ``sandbox-login`` container, or None.
    ``gate_stopped`` is True only when Docker lists that service's containers
    and every one is stopped (``login.gate_state``): a stop erased the tmpfs, so
    no link or session survives. No container at all proves nothing.
    ``gate_source`` is the runtime the gate was started with, read from its
    container command; list and revoke run it, never this checkout's, so a
    migrate without a reapply cannot make a live link read as absent. None
    when the command is not the expected loader shape.
    """
    target: ledger.Target
    entry: dict
    gate: str | None
    gate_stopped: bool
    wordpress: str | None
    wordpress_service: WordPressService | ledger.WordPressCleanup | None = None
    gate_source: str | None = field(default=None, repr=False)
    limit: int | None = None

    def manage(self, verb, name, *extra):
        if verb not in ("list", "revoke"):
            raise ShareRefusal("share_runtime_unknown", "only list and revoke run on a located gate")
        from sandbox.commands.hosting import _remote_checked
        # Reuse the public validator for the fixed verb/id contract.
        login.site_command("unused", verb, name, *extra)
        if self.gate is None:
            if self.gate_stopped:
                if verb == "list":
                    return {"ok": True, "links": [], "sessions": []}
                if extra == ("all", "mail"):
                    return {"ok": True, "revoked_links": 0, "revoked_sessions": 0}
                raise login.LoginServiceError("site_link_unknown", "the stopped share gate holds no live link")
            raise ShareRefusal("share_runtime_unknown", "the share gate is not running")
        if self.gate_source is None:
            raise ShareRefusal("share_protocol_unsupported", "the running share gate was started by an "
                                                             "unknown Sandbox version; reapply the stack")
        output = _remote_checked(self.entry, shlex.join([
            *_limited(self.limit), "docker", "exec", "-i", self.gate,
            *login.site_argv(verb, name, *extra, source=self.gate_source)]), timeout=60)
        return login.parse_site_reply(output)

    def _wordpress_exec(self, script):
        from sandbox.commands.hosting import _remote_checked
        if self.wordpress is None:
            raise ShareRefusal("share_runtime_unknown", "the WordPress container is not running")
        return _remote_checked(self.entry, shlex.join([
            "docker", "exec", "-i", self.wordpress, "sh", "-c", script]), timeout=60)

    def remove_wordpress(self, wp: ledger.WordPressCleanup):
        """Remove one recorded grant's key file by its exact name."""
        from sandbox.hosting.share import stack_page
        path = posixpath.join(stack_page.key_directory(wp.container_path),
                             f"{stack_page.KEY_FILE_PREFIX}{wp.expires_at}-{wp.key_id}.php")
        return self._wordpress_exec(
            f"rm -f -- {shlex.quote(path)} && test ! -e {shlex.quote(path)} && echo sandbox-key-absent")

    def remove_legacy_wordpress(self, link_id):
        """Remove this selected legacy link's key, or every key file for ``all``."""
        from sandbox.hosting.share import stack_page, LINK_ID_RE
        if self.wordpress_service is None or link_id.startswith("s-"):
            return 0
        if link_id != "all" and not LINK_ID_RE.fullmatch(link_id):
            raise ShareRefusal("site_link_unknown", "an exact link id is required")
        directory = stack_page.key_directory(self.wordpress_service.container_path)
        pattern = (shlex.quote(directory + "/" + stack_page.KEY_FILE_PREFIX)
                   + ("*-*.php" if link_id == "all" else "*-" + link_id[2:] + ".php"))
        output = self._wordpress_exec(
            "set -eu; n=0; for f in " + pattern + "; do [ -e \"$f\" ] || continue; "
            "rm -f -- \"$f\"; test ! -e \"$f\"; n=$((n+1)); done; printf '%s\\n' \"$n\"")
        if not isinstance(output, str) or not output.strip().isdigit() or len(output.strip()) > 6:
            raise ShareRefusal("share_cleanup_pending", "WordPress removal was not confirmed")
        return int(output.strip())


def docker_daemon(entry) -> str:
    """The ``docker info`` ID of the daemon the remote's Docker CLI talks to now.

    A grant records it at mint. Cleanup settles a link by absence (no such
    link, a stopped gate, a missing key) only on that same daemon: another
    daemon's containers know nothing of the link.
    """
    from sandbox.commands.hosting import _remote_checked
    raw = _remote_checked(entry, shlex.join(["docker", "info", "--format", "{{.ID}}"]), timeout=20)
    value = raw.strip() if isinstance(raw, str) else ""
    if ledger.DOCKER_DAEMON_ID.fullmatch(value) is None:
        raise ShareRefusal("share_runtime_unknown", "the Docker daemon id could not be read")
    return value


def _limited(seconds):
    """Let the target end a slow read itself, before the channel's own time limit does.

    Inside a job on the server, a command the channel has to stop leaves the whole job
    "completion unknown" and blocks the rest of it. An exit code of ``timeout`` does not.
    """
    return () if seconds is None else ("timeout", "--foreground", "-k", "2", str(seconds))


def _containers(entry, compose_project, service, limit=None):
    """[(full id, state)] of one Compose service's non one-off containers, in any state."""
    from sandbox.commands.hosting import _remote_checked
    raw = _remote_checked(entry, shlex.join([
        *_limited(limit), "docker", "ps", "-a", "--no-trunc", "--format", "{{.ID}} {{.State}}",
        "--filter", f"label=com.docker.compose.project={compose_project}",
        "--filter", f"label=com.docker.compose.service={service}",
        "--filter", "label=com.docker.compose.oneoff=False"]), timeout=20)
    rows = []
    for line in (raw if isinstance(raw, str) else "").splitlines():
        if not line.strip():
            continue
        match = re.fullmatch(r"([0-9a-f]{64}) ([a-z]+)", line.strip())
        if match is None:
            raise ShareRefusal("share_runtime_unknown", "docker could not list the target's containers")
        rows.append((match[1], match[2]))
    if not isinstance(raw, str) or len(rows) > 8:
        raise ShareRefusal("share_runtime_unknown", "docker could not list the target's containers")
    return rows


def locate(target, entry, wordpress=None, *, limit=None):
    """The target's gate and WordPress containers by Compose labels; no lease, no compose files.

    ``limit`` (seconds, under 18) makes the target end each read itself (``_limited``).
    """
    from sandbox.core import _hosting as hosting
    if not entry or not entry.get("provisioned"):
        raise ShareRefusal("share_runtime_unknown", "original remote is unavailable")
    project = hosting.compose_project_name({"project": target.project, "environment": target.environment})
    try:
        gate, stopped = login.gate_state(_containers(entry, project, login.SERVICE_NAME, limit))
    except login.LoginServiceError:
        raise ShareRefusal("share_runtime_unknown", "the target runs more than one share gate") from None
    source = None
    if gate is not None:
        from sandbox.commands.hosting import _remote_checked
        raw = _remote_checked(entry, shlex.join([
            *_limited(limit), "docker", "inspect", "--type", "container", "--format", "{{json .Config.Cmd}}",
            gate]), timeout=20)
        try:
            source = login.gate_runtime_source(json.loads(raw) if isinstance(raw, str) and len(raw) <= 2097152
                                               else None)
        except (ValueError, login.LoginServiceError):
            source = None
    wordpress_id = None
    if wordpress is not None:
        sites = [ident for ident, state in _containers(entry, project, wordpress.service, limit) if state == "running"]
        if len(sites) > 1:
            raise ShareRefusal("share_runtime_unknown", "the target runs more than one WordPress container")
        wordpress_id = sites[0] if sites else None
    return LocatedRuntime(target, entry, gate, stopped, wordpress_id, wordpress, source, limit)
