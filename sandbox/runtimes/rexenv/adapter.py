"""RexEnv backend: WordPress site lifecycle in Sandbox's own RexEnv instance.

docs/research/rexenv-runtime.md sections 1, 3, 5 and 6. The backend answers the
runtime service's ``invoke(OperationRequest)`` contract for the
``owned_native``/``rexenv`` selection and exposes the lifecycle steps directly
for later slices. It never falls back to Docker: a RexEnv outage or an
unsupported feature is a typed refusal that names ``--runtime docker`` as the
explicit alternative.

Composition supplies three things this module does not own: the RexEnv client,
a binding store that keeps the binding in the instance block, and a resolver
from an operation request to a ``RexEnvSite`` (instance name, ``wp_dir``, PHP
version, canonical URL, plugins, constants).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from types import MappingProxyType
from typing import Any, Protocol
import uuid

from ..base import OperationRequest, OperationResult
from . import execution
from .binding import (BindingError, RexEnvBinding, is_native_name, list_sites,
                      matching_sites, native_name, pending_binding,
                      reconcile_pending_binding, site_with_id, url_host)
from .client import RexError

REX_GROUP = "sandbox-rex"
NAMESPACE_HTTP_PORT = 18088
MAIL_SMTP_PORT = 11025
DOCKER_ALTERNATIVE = ("Create this site with --runtime docker "
                      '(wordpressRuntime {"mode": "compose"}).')
RECREATE_ALTERNATIVE = ("Export the site, recreate it with the new web tier, then import; "
                        "or use --runtime docker.")
LOOPBACK_MU_PLUGIN = "00-sandbox-loopback.php"
MAIL_MU_PLUGIN = "00-sandbox-mail.php"
_PLUGIN_SLUG_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,99}")
_CONSTANT_RE = re.compile(r"[A-Z_][A-Z0-9_]{0,99}")
_OUTPUT_LIMIT = 65536
RUNTIME = MappingProxyType({"mode": "owned_native", "adapter": "rexenv",
                            "isolation": "dedicated_host_user"})


class RexEnvRefusal(Exception):
    """A typed refusal; ``code`` is stable and nothing falls back to Docker."""

    def __init__(self, code: str, message: str, *, capability: str | None = None,
                 suggestion: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.capability = capability
        self.suggestion = suggestion


def unsupported(capability: str, message: str) -> RexEnvRefusal:
    return RexEnvRefusal("unsupported_capability", message, capability=capability,
                         suggestion=DOCKER_ALTERNATIVE)


@dataclass(frozen=True)
class RexEnvSite:
    """What composition resolved for one instance; validated at the boundary."""

    instance: str
    wp_dir: str
    php_version: str
    canonical_url: str
    server: str = "nginx"
    generation: int = 1
    plugins: Mapping[str, str] = field(default_factory=dict)
    activate: tuple[str, ...] = ()
    constants: Mapping[str, Any] = field(default_factory=dict)
    xdebug: bool = False
    multisite: bool = False
    object_cache: str | None = None

    def __post_init__(self) -> None:
        native_name(self.instance)
        if not isinstance(self.wp_dir, str) or not os.path.isabs(self.wp_dir) \
                or "\x00" in self.wp_dir:
            raise BindingError("invalid_path", "wp_dir must be an absolute path")
        url_host(self.canonical_url)
        object.__setattr__(self, "plugins", MappingProxyType(dict(self.plugins)))
        object.__setattr__(self, "constants", MappingProxyType(dict(self.constants)))
        object.__setattr__(self, "activate", tuple(self.activate))
        for slug, source in self.plugins.items():
            if not isinstance(slug, str) or not _PLUGIN_SLUG_RE.fullmatch(slug):
                raise BindingError("invalid_plugin", f"plugin slug {slug!r} is invalid")
            if not isinstance(source, str) or not os.path.isabs(source):
                raise BindingError("invalid_plugin", f"plugin {slug} source must be absolute")
        for slug in self.activate:
            if not isinstance(slug, str) or not _PLUGIN_SLUG_RE.fullmatch(slug):
                raise BindingError("invalid_plugin", f"plugin slug {slug!r} is invalid")
        for name in self.constants:
            if not isinstance(name, str) or not _CONSTANT_RE.fullmatch(name):
                raise BindingError("invalid_constant", f"constant name {name!r} is invalid")

    @property
    def native_name(self) -> str:
        return native_name(self.instance)


class BindingStore(Protocol):
    def load(self, instance: str) -> Mapping | None: ...

    def save(self, instance: str, binding: Mapping | None) -> None: ...


class _Trace:
    """Whether an operation has changed anything yet, for truthful results."""

    def __init__(self) -> None:
        self.mutated = False


def require_supported(site: RexEnvSite) -> None:
    """Refuse features RexEnv does not provide here; never a Docker fallback."""
    if site.xdebug:
        raise unsupported("wordpress.debug", "Xdebug is not available in RexEnv on Linux")
    if site.multisite:
        raise unsupported("wordpress.multisite", "multisite is not supported on RexEnv yet")
    if site.object_cache not in (None, "", "none", "redis"):
        raise unsupported("wordpress.object-cache",
                          f"object cache {site.object_cache!r} is not available in RexEnv")
    if site.server != "nginx":
        raise unsupported("wordpress.server",
                          f"web server {site.server!r} is not covered by the RexEnv live suite")


def php_literal(value: object) -> str:
    if value is True:
        return "true"
    if value is False:
        return "false"
    if value is None:
        return "null"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float) and value == value and value not in (float("inf"), float("-inf")):
        return repr(value)
    raise RexEnvRefusal("invalid_constant", "constants must be text, numbers, booleans or null")


def loopback_mu_plugin() -> str:
    """Self-requests stay in the namespace: 127.0.0.1:18088 with the site's Host."""
    return (
        "<?php\n"
        "/* Sandbox (RexEnv): send requests for this site's own URL to the\n"
        "   instance nginx inside the namespace. Generated by ./sb. */\n"
        "if ( isset( $_SERVER['HTTP_X_FORWARDED_PROTO'] )\n"
        "     && 'https' === strtolower( (string) $_SERVER['HTTP_X_FORWARDED_PROTO'] ) ) {\n"
        "    $_SERVER['HTTPS'] = 'on';\n"
        "}\n"
        "add_filter( 'pre_http_request', function ( $pre, $parsed_args, $url ) {\n"
        "    if ( false !== $pre || ! empty( $parsed_args['_sandbox_loopback'] ) ) {\n"
        "        return $pre;\n"
        "    }\n"
        "    $known = array();\n"
        "    foreach ( array( home_url(), site_url() ) as $origin ) {\n"
        "        $parts = wp_parse_url( $origin );\n"
        "        if ( is_array( $parts ) && ! empty( $parts['host'] ) ) {\n"
        "            $known[] = strtolower( $parts['host'] );\n"
        "        }\n"
        "    }\n"
        "    $known = array_unique( $known );\n"
        "    $max = isset( $parsed_args['redirection'] ) ? (int) $parsed_args['redirection'] : 5;\n"
        "    $current = $url;\n"
        "    for ( $hop = 0; ; $hop++ ) {\n"
        "        $dest = wp_parse_url( $current );\n"
        "        $host = is_array( $dest ) ? strtolower( (string) ( $dest['host'] ?? '' ) ) : '';\n"
        "        if ( '' === $host || ! in_array( $host, $known, true ) ) {\n"
        "            if ( 0 === $hop ) {\n"
        "                return $pre;\n"
        "            }\n"
        "            $args = $parsed_args;\n"
        "            $args['_sandbox_loopback'] = true;\n"
        "            $args['redirection'] = max( 0, $max - $hop );\n"
        "            return wp_remote_request( $current, $args );\n"
        "        }\n"
        "        $path = $dest['path'] ?? '/';\n"
        "        $query = isset( $dest['query'] ) ? '?' . $dest['query'] : '';\n"
        "        $scheme = strtolower( (string) ( $dest['scheme'] ?? 'http' ) );\n"
        "        $args = $parsed_args;\n"
        "        $args['_sandbox_loopback'] = true;\n"
        "        $args['redirection'] = 0;\n"
        "        $args['headers'] = isset( $args['headers'] ) && is_array( $args['headers'] )\n"
        "            ? $args['headers'] : array();\n"
        "        $args['headers']['Host'] = $host;\n"
        "        $args['headers']['X-Forwarded-Proto'] = $scheme;\n"
        f"        $response = wp_remote_request( 'http://127.0.0.1:{NAMESPACE_HTTP_PORT}'"
        " . $path . $query, $args );\n"
        "        if ( is_wp_error( $response ) ) {\n"
        "            return $response;\n"
        "        }\n"
        "        $code = (int) wp_remote_retrieve_response_code( $response );\n"
        "        $location = wp_remote_retrieve_header( $response, 'location' );\n"
        "        if ( ! in_array( $code, array( 301, 302, 303, 307, 308 ), true )\n"
        "             || empty( $location ) || $hop >= $max ) {\n"
        "            return $response;\n"
        "        }\n"
        "        $current = preg_match( '#^https?://#i', $location ) ? $location\n"
        "            : $scheme . '://' . $host . ( '/' === $location[0] ? '' : '/' ) . $location;\n"
        "    }\n"
        "}, 10, 3 );\n"
    )


def mail_mu_plugin() -> str:
    """PHP mail goes to the instance's Mailpit inside the namespace."""
    return (
        "<?php\n"
        "/* Sandbox (RexEnv): route PHP mail to the instance Mailpit.\n"
        "   Generated by ./sb. */\n"
        "add_action( 'phpmailer_init', function ( $phpmailer ) {\n"
        "    $phpmailer->isSMTP();\n"
        "    $phpmailer->Host        = '127.0.0.1';\n"
        f"    $phpmailer->Port        = {MAIL_SMTP_PORT};\n"
        "    $phpmailer->SMTPAuth    = false;\n"
        "    $phpmailer->SMTPSecure  = '';\n"
        "    $phpmailer->SMTPAutoTLS = false;\n"
        "} );\n"
        "add_filter( 'wp_mail_from', function ( $from ) {\n"
        "    return ( $from && 'wordpress@localhost' !== $from )\n"
        "        ? $from : 'wordpress@sandbox.test';\n"
        "}, 1 );\n"
    )


def prepare_shared_dir(path: str, *, group: str = REX_GROUP, platform: str | None = None,
                       runner: Callable[..., Any] = subprocess.run) -> dict:
    """Create ``path`` so both the Sandbox user and the instance user can write it.

    Linux: group ``sandbox-rex``, setgid, mode 2775 and a default ACL when
    ``setfacl`` exists. Elsewhere (developer machines, tests) only the
    directory is created.
    """
    target = Path(path)
    target.mkdir(parents=True, exist_ok=True)
    if not (platform or sys.platform).startswith("linux"):
        return {"shared": False, "reason": "not_linux"}
    import grp
    try:
        gid = grp.getgrnam(group).gr_gid
    except KeyError as exc:
        raise RexError("rexenv_not_installed", f"group {group} does not exist; "
                       "install the Sandbox RexEnv instance first") from exc
    os.chown(target, -1, gid)
    os.chmod(target, 0o2775)
    setfacl = shutil.which("setfacl")
    if setfacl:
        runner([setfacl, "-m", f"g:{group}:rwX,d:g:{group}:rwX", str(target)],
               capture_output=True, text=True, timeout=30, check=False)
    return {"shared": True, "acl": bool(setfacl)}


def wp_dir_conflict(path: str) -> str | None:
    """Why ``path`` cannot become a new site's docroot, or None when it can.

    A leftover tree (a Docker instance of the same name leaves its files
    owned by the container user) must not be adopted, chowned or deleted.
    """
    target = Path(path)
    try:
        stat = target.lstat()
    except FileNotFoundError:
        return None
    if target.is_symlink() or not target.is_dir():
        return "is not a directory"
    if stat.st_uid != os.getuid():
        return f"belongs to uid {stat.st_uid}, not this user"
    try:
        if any(target.iterdir()):
            return "is not empty"
    except OSError:
        return "cannot be read"
    return None


def remove_wp_dir(path: str) -> bool:
    """Remove Sandbox's own docroot after RexEnv confirmed the site is gone."""
    target = Path(path)
    if not target.is_absolute() or len(target.parts) < 4:
        raise RexEnvRefusal("unsafe_path", "refusing to remove a shallow wp_dir")
    if target.is_symlink():
        raise RexEnvRefusal("unsafe_path", "refusing to remove a symlinked wp_dir")
    if not target.exists():
        return False
    shutil.rmtree(target)
    return True


def probe_http(url: str, timeout: float = 5) -> int | None:
    """HTTP status of one GET without following redirects; None when unreachable."""
    import urllib.error
    import urllib.request

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None

    opener = urllib.request.build_opener(_NoRedirect())
    try:
        with opener.open(urllib.request.Request(url, method="GET"), timeout=timeout) as reply:
            return reply.status
    except urllib.error.HTTPError as exc:
        return exc.code
    except (urllib.error.URLError, OSError, ValueError):
        return None


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(text)
    os.chmod(temporary, 0o664)
    os.replace(temporary, path)


def write_mu_plugins(wp_dir: str) -> tuple[str, ...]:
    mu_dir = Path(wp_dir) / "wp-content" / "mu-plugins"
    _write_text(mu_dir / LOOPBACK_MU_PLUGIN, loopback_mu_plugin())
    _write_text(mu_dir / MAIL_MU_PLUGIN, mail_mu_plugin())
    return (LOOPBACK_MU_PLUGIN, MAIL_MU_PLUGIN)


def link_plugins(wp_dir: str, plugins: Mapping[str, str]) -> tuple[str, ...]:
    """Symlink each plugin at depth 1 under wp-content/plugins."""
    root = Path(wp_dir) / "wp-content" / "plugins"
    root.mkdir(parents=True, exist_ok=True)
    linked = []
    for slug, source in sorted(plugins.items()):
        target = root / slug
        if target.is_symlink():
            if os.readlink(target) == source:
                linked.append(slug)
                continue
            target.unlink()
        elif target.exists():
            raise RexEnvRefusal("plugin_path_conflict",
                                f"wp-content/plugins/{slug} exists and is not a Sandbox link")
        target.symlink_to(source, target_is_directory=True)
        linked.append(slug)
    return tuple(linked)


class RexEnvBackend:
    """``owned_native``/``rexenv`` WordPress backend."""

    adapter_id = "rexenv"
    kinds = ("wordpress",)
    capabilities = frozenset({"ensure", "status", "start", "stop", "resume", "suspend",
                              "apply", "destroy", "exec"})

    def __init__(self, client, *, store: BindingStore,
                 resolve_site: Callable[[OperationRequest], RexEnvSite] | None = None,
                 prepare_dir: Callable[[str], Any] = prepare_shared_dir,
                 remove_dir: Callable[[str], Any] = remove_wp_dir,
                 dir_conflict: Callable[[str], str | None] = wp_dir_conflict,
                 http_probe: Callable[[str], int | None] = probe_http,
                 tool_paths: Sequence[str] = (),
                 operation_id: Callable[[], str] = lambda: uuid.uuid4().hex) -> None:
        self.client = client
        self.store = store
        self.resolve_site = resolve_site
        self.prepare_dir = prepare_dir
        self.remove_dir = remove_dir
        self.dir_conflict = dir_conflict
        self.http_probe = http_probe
        self.tool_paths = tuple(tool_paths)
        self.operation_id = operation_id

    # Binding store ---------------------------------------------------------

    def load_binding(self, instance: str) -> RexEnvBinding | None:
        stored = self.store.load(instance)
        return None if stored is None else RexEnvBinding.from_dict(stored)

    def _save(self, instance: str, binding: RexEnvBinding | None) -> None:
        self.store.save(instance, None if binding is None else binding.to_dict())

    # Execution helpers -----------------------------------------------------

    def _wp(self, binding: RexEnvBinding, site: RexEnvSite, argv: Sequence[str], *,
            key: str, timeout: int = 120):
        result = execution.wp_cli(self.client, binding, site.wp_dir, argv, key=key,
                                  timeout=timeout, paths=self.tool_paths)
        if result.returncode != 0:
            # Only the subcommand: constant values may be secrets.
            raise RexError("wp_cli_failed", f"wp {' '.join(argv[:2])} exited "
                           f"{result.returncode}", returncode=result.returncode)
        return result

    def pin_constants(self, binding: RexEnvBinding, site: RexEnvSite, constants: Mapping,
                      *, key: str) -> tuple[str, ...]:
        """Literal ``wp config set`` for each constant (values never echoed)."""
        names = []
        for index, (name, value) in enumerate(constants.items()):
            if not isinstance(name, str) or not _CONSTANT_RE.fullmatch(name):
                raise RexEnvRefusal("invalid_constant", f"constant name {name!r} is invalid")
            if isinstance(value, str):
                argv = ("config", "set", name, value, "--type=constant")
            else:
                argv = ("config", "set", name, php_literal(value), "--raw", "--type=constant")
            self._wp(binding, site, argv, key=f"{key}-const-{index}")
            names.append(name)
        return tuple(names)

    def add_alias(self, binding: RexEnvBinding, host: str) -> None:
        try:
            self.client.rex("site", "domains", binding.native_name, "--add-alias", host)
        except RexError as exc:
            if "already" not in str(exc).lower():
                raise

    def _finish_site(self, binding: RexEnvBinding, site: RexEnvSite, *, key: str) -> dict:
        """Idempotent steps after the site exists: alias, URL pin, files, constants."""
        host = url_host(binding.canonical_url)
        self.add_alias(binding, host)
        self.pin_constants(binding, site, {"WP_HOME": binding.canonical_url,
                                           "WP_SITEURL": binding.canonical_url},
                           key=f"{key}-url")
        mu_plugins = write_mu_plugins(site.wp_dir)
        linked = link_plugins(site.wp_dir, site.plugins)
        if site.activate:
            self._wp(binding, site, ("plugin", "activate", *site.activate),
                     key=f"{key}-activate", timeout=300)
        constants = self.pin_constants(binding, site, site.constants, key=f"{key}-config")
        return {"alias": host, "mu_plugins": list(mu_plugins), "plugins": list(linked),
                "constants": list(constants)}

    # Lifecycle -------------------------------------------------------------

    def create(self, site: RexEnvSite, *, trace: _Trace | None = None) -> dict:
        trace = trace or _Trace()
        require_supported(site)
        binding = self.load_binding(site.instance)
        if binding is not None and binding.native_name != site.native_name:
            raise RexEnvRefusal("binding_mismatch", "stored binding names another site")
        if binding is not None and binding.pending_operation_id is None:
            raise RexEnvRefusal("binding_exists", f"{binding.native_name} already exists; "
                                "use ensure or apply")
        fresh = binding is None
        if binding is None:
            conflict = self.dir_conflict(site.wp_dir)
            if conflict:
                # Drop the reservation: nothing was created, and a pending
                # binding would let delete remove a tree this site never owned.
                self._save(site.instance, None)
                raise RexEnvRefusal("wp_dir_conflict", f"{site.wp_dir} already exists and "
                                    f"{conflict}; nothing was created",
                                    suggestion="Remove that directory (it is likely left by "
                                    "a Docker instance of the same name) or pick another "
                                    "label, then ensure again.")
            binding = pending_binding(site.instance, php_version=site.php_version,
                                      canonical=site.canonical_url,
                                      operation_id=self.operation_id(),
                                      generation=site.generation, server=site.server)
            # Durable before any RexEnv effect, so a crash can be reconciled.
            self._save(site.instance, binding)
            trace.mutated = True
        # A fresh key per attempt: a retry never collides with an earlier unit.
        key = f"create-{site.instance}-{self.operation_id()}"
        created = False
        if binding.pending:
            try:
                binding = reconcile_pending_binding(self.client, binding)
            except (RexError, BindingError):
                if fresh:
                    # Nothing reached RexEnv yet (an unreachable or missing
                    # instance), so the reservation would only lock the project.
                    self._save(site.instance, None)
                raise
            if binding.pending:
                try:
                    self.prepare_dir(site.wp_dir)
                except OSError as exc:
                    if fresh:
                        self._save(site.instance, None)
                    raise RexError("wp_dir_unwritable", f"cannot prepare {site.wp_dir}: "
                                   f"{exc.strerror or exc}") from exc
                trace.mutated = True
                self.client.rex("site", "create", binding.native_name, "--type", "wordpress",
                                "--php", binding.php_version, "--db", "mariadb",
                                "--server", binding.server, "--path", site.wp_dir,
                                timeout=900)
                created = True
                binding = reconcile_pending_binding(self.client, binding)
                if binding.pending:
                    raise RexError("site_readback_failed", f"RexEnv did not list "
                                   f"{binding.native_name} after create; ensure again to "
                                   "reconcile")
            self._save(site.instance, binding)
        trace.mutated = True
        finished = self._finish_site(binding, site, key=key)
        binding = binding.settled()
        self._save(site.instance, binding)
        return {"state": "created" if created else "reconciled",
                "binding": binding.to_dict(), **finished}

    def _bound(self, instance: str, *, trace: _Trace | None = None) -> RexEnvBinding:
        binding = self.load_binding(instance)
        if binding is None:
            raise RexEnvRefusal("instance_missing", f"no RexEnv site is bound to {instance}; "
                                "run ensure first")
        if binding.pending:
            reconciled = reconcile_pending_binding(self.client, binding)
            if reconciled.pending:
                raise RexEnvRefusal("binding_pending", f"{binding.native_name} was never "
                                    "created; run ensure to finish it")
            self._save(instance, reconciled)
            if trace is not None:
                trace.mutated = True
            binding = reconciled
        return binding

    def start(self, site: RexEnvSite, *, trace: _Trace | None = None) -> dict:
        binding = self._bound(site.instance, trace=trace)
        self.client.rex("site", "start", _site_name(binding))
        if trace is not None:
            trace.mutated = True
        return {"state": "running", "binding": binding.to_dict()}

    def stop(self, site: RexEnvSite, *, trace: _Trace | None = None) -> dict:
        binding = self._bound(site.instance, trace=trace)
        # Only ever this site: the instance is shared by every workspace.
        self.client.rex("site", "stop", _site_name(binding))
        if trace is not None:
            trace.mutated = True
        return {"state": "stopped", "binding": binding.to_dict()}

    def ensure(self, site: RexEnvSite, *, trace: _Trace | None = None) -> dict:
        trace = trace or _Trace()
        binding = self.load_binding(site.instance)
        if binding is None or binding.pending_operation_id is not None:
            return self.create(site, trace=trace)
        require_supported(site)
        return self.start(site, trace=trace)

    def delete(self, site: RexEnvSite, *, trace: _Trace | None = None) -> dict:
        trace = trace or _Trace()
        binding = self.load_binding(site.instance)
        if binding is None:
            return {"state": "absent", "removed_wp_dir": False}
        if binding.native_name != site.native_name:
            raise RexEnvRefusal("binding_mismatch", "stored binding names another site")
        reply = list_sites(self.client)
        if binding.pending:
            binding = reconcile_pending_binding(self.client, binding, reply=reply)
        rows = matching_sites(reply, binding.native_name)
        if binding.site_id is not None:
            if len(rows) > 1:
                raise RexEnvRefusal("site_ambiguous", f"{len(rows)} RexEnv sites are named "
                                    f"{binding.native_name}; refusing to delete")
            if rows and rows[0]["site_id"] != binding.site_id:
                raise RexEnvRefusal("site_id_mismatch", f"{binding.native_name} has id "
                                    f"{rows[0]['site_id']}, not the bound "
                                    f"{binding.site_id}; refusing to delete")
            others = [row for row in site_with_id(reply, binding.site_id)
                      if binding.native_name not in {row.get("name"), row.get("domain")}]
            if others:
                raise RexEnvRefusal("site_id_mismatch", f"site id {binding.site_id} "
                                    "belongs to another site; refusing to delete")
            if rows:
                trace.mutated = True
                # Without --yes rex asks on stdin and aborts.
                self.client.rex("site", "delete", _site_name(binding), "--yes", timeout=300)
                if matching_sites(list_sites(self.client), binding.native_name):
                    raise RexError("site_delete_unconfirmed", f"{binding.native_name} is "
                                   "still listed after delete")
        try:
            removed = bool(self.remove_dir(site.wp_dir))
        except OSError as exc:
            # The binding stays, so delete can run again once the tree is fixed.
            raise RexError("wp_dir_remove_failed", f"cannot remove {site.wp_dir}: "
                           f"{exc.strerror or exc}; fix its permissions and delete "
                           "again") from exc
        trace.mutated = True
        self._save(site.instance, None)
        return {"state": "deleted", "removed_wp_dir": removed,
                "site_id": binding.site_id}

    def apply(self, site: RexEnvSite, *, trace: _Trace | None = None) -> dict:
        trace = trace or _Trace()
        binding = self._bound(site.instance, trace=trace)
        if site.server != binding.server:
            raise RexEnvRefusal("recreate_required",
                                f"changing the web server from {binding.server} to "
                                f"{site.server} needs a new site",
                                capability="wordpress.server-switch",
                                suggestion=RECREATE_ALTERNATIVE)
        require_supported(site)
        changed = []
        key = f"apply-{site.instance}-{self.operation_id()}"
        if site.php_version != binding.php_version:
            trace.mutated = True
            self.client.rex("site", "php", _site_name(binding), site.php_version)
            binding = replace(binding, php_version=site.php_version)
            self._save(site.instance, binding)
            changed.append("php")
        if site.canonical_url != binding.canonical_url:
            trace.mutated = True
            old = binding.canonical_url
            binding = replace(binding, canonical_url=site.canonical_url)
            self.add_alias(binding, url_host(site.canonical_url))
            self.pin_constants(binding, site, {"WP_HOME": site.canonical_url,
                                               "WP_SITEURL": site.canonical_url},
                               key=f"{key}-url")
            self._wp(binding, site, ("search-replace", old, site.canonical_url,
                                     "--skip-columns=guid"), key=f"{key}-replace",
                     timeout=900)
            self._save(site.instance, binding)
            changed.append("canonical_url")
        trace.mutated = True
        write_mu_plugins(site.wp_dir)
        link_plugins(site.wp_dir, site.plugins)
        constants = self.pin_constants(binding, site, site.constants, key=f"{key}-config")
        return {"state": "applied", "changed": changed, "constants": list(constants),
                "binding": binding.to_dict()}

    def status(self, site: RexEnvSite) -> dict:
        binding = self.load_binding(site.instance)
        if binding is None:
            return {"state": "absent", "running": False}
        if binding.pending:
            reconciled = reconcile_pending_binding(self.client, binding)
            if reconciled.pending:
                return {"state": "pending", "running": False, "binding": binding.to_dict()}
            binding = reconciled
        info = self.client.rex("site", "info", _site_name(binding))
        observed = {key: info[key] for key in ("status", "state", "running", "php", "server")
                    if isinstance(info, Mapping) and key in info}
        code = self.http_probe(binding.canonical_url)
        reachable = code is not None and code < 500
        return {"state": "running" if reachable else "unreachable", "running": reachable,
                "http_status": code, "url": binding.canonical_url, "site": observed,
                "binding": binding.to_dict()}

    def exec(self, site: RexEnvSite, argv: Sequence[str], *, key: str, timeout: int = 900,
             cwd: str | None = None) -> dict:
        binding = self._bound(site.instance)
        result = execution.exec_cmd(self.client, binding, cwd or site.wp_dir, argv, key=key,
                                    timeout=timeout, paths=self.tool_paths)
        return {"ok": result.returncode == 0, "exit_code": result.returncode,
                "stdout": result.stdout[-_OUTPUT_LIMIT:],
                "stderr": result.stderr[-_OUTPUT_LIMIT:], "unit": result.unit}

    # Runtime service contract ---------------------------------------------

    def invoke(self, request: OperationRequest) -> OperationResult:
        trace = _Trace()
        try:
            if self.resolve_site is None:
                raise RexEnvRefusal("rexenv_unconfigured", "no RexEnv site resolver is wired")
            site = self.resolve_site(request)
            operation = request.operation
            if operation == "ensure":
                data = self.ensure(site, trace=trace)
                # The ensure contract callers parse: which instance, at which URL.
                data.update(instance=site.instance,
                            url=(data.get("binding") or {}).get("canonical_url"))
            elif operation in {"start", "resume"}:
                data = self.start(site, trace=trace)
            elif operation in {"stop", "suspend"}:
                data = self.stop(site, trace=trace)
            elif operation == "destroy":
                data = self.delete(site, trace=trace)
            elif operation == "apply":
                data = self.apply(site, trace=trace)
            elif operation == "status":
                data = self.status(site)
            elif operation == "exec":
                arguments = request.arguments
                data = self.exec(site, arguments.get("argv") or (),
                                 key=str(arguments.get("key") or f"exec-{self.operation_id()}"),
                                 timeout=arguments.get("timeout", 900),
                                 cwd=arguments.get("cwd"))
                ok = data.pop("ok")
                return _result(request, ok, "completed", mutated=True, **data)
            else:
                raise unsupported(operation, f"{operation} is not available on RexEnv")
        except RexEnvRefusal as exc:
            state = "unsupported" if exc.code == "unsupported_capability" else "blocked"
            reason = {"code": exc.code, "message": str(exc)}
            if exc.capability:
                reason["capability"] = exc.capability
            extra = {"suggestion": exc.suggestion} if exc.suggestion else {}
            return _result(request, False, state, mutated=trace.mutated, reason=reason, **extra)
        except (BindingError, execution.ExecutionRefused) as exc:
            return _result(request, False, "blocked", mutated=trace.mutated,
                           reason={"code": exc.code, "message": str(exc)})
        except RexError as exc:
            # A RexEnv outage refuses; it never creates a Docker site instead.
            return _result(request, False, "failed", mutated=trace.mutated,
                           reason={"code": exc.code, "message": str(exc)},
                           suggestion=DOCKER_ALTERNATIVE)
        return _result(request, True, data.pop("state"), mutated=trace.mutated, **data)


def _site_name(binding: RexEnvBinding) -> str:
    if not is_native_name(binding.native_name):
        raise RexEnvRefusal("invalid_binding", "refusing a rex command without a site name")
    return binding.native_name


def _result(request: OperationRequest, ok: bool, state: str, *, mutated: bool,
            **data) -> OperationResult:
    return OperationResult(ok, request.operation, request.project_root, "wordpress", {
        "ok": ok, "runtime": dict(RUNTIME), "state": state, "mutated": mutated, **data,
    })
