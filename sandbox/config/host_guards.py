"""Host settings for paths and commands that belong to another tenant of the server.

Both settings are machine configuration of the host that runs the hosting code,
read from its own ``$SANDBOX_HOME/sandbox.local.yml``:

* ``hosting.native.forbidden_roots``: absolute directories a native target's
  ``wp_dir`` may never be in or under.
* ``hosting.site_baseline.guard_check``: the one readiness command (an argv list)
  a ``site_baseline`` capability may declare.

An unset key, or no ``sandbox.local.yml`` at all, gives the built-in fallback.
A file that exists but cannot be read or parsed, or a value that is present but
invalid, raises :class:`HostGuardConfigError`: an operator's setting is never
silently replaced by the fallback.
"""
from __future__ import annotations

from collections.abc import Mapping
import posixpath
import re

# Built-in fallbacks. They hold the values the first co-tenant needed, so a host
# that sets nothing behaves as before these settings existed.
DEFAULT_FORBIDDEN_ROOTS = ("/srv/miu-data", "/etc/xs-rexenv")
DEFAULT_GUARD_CHECK = ("/usr/local/bin/miu-site", "guard-status", "--json")

_PATH = re.compile(r"/[A-Za-z0-9._/-]*\Z")
_ARG = re.compile(r"[A-Za-z0-9._/=:,@+-]{1,256}\Z")
MAX_FORBIDDEN_ROOTS = 32
MAX_GUARD_ARGS = 16


class HostGuardConfigError(ValueError):
    """A host guard setting is present but invalid."""


def _block(config: Mapping | None, name: str) -> Mapping | None:
    hosting = (config or {}).get("hosting")
    if hosting is None:
        return None
    if not isinstance(hosting, Mapping):
        raise HostGuardConfigError("hosting must be an object")
    block = hosting.get(name)
    if block is None:
        return None
    if not isinstance(block, Mapping):
        raise HostGuardConfigError(f"hosting.{name} must be an object")
    return block


def normalize_forbidden_roots(value: object) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)) or len(value) > MAX_FORBIDDEN_ROOTS:
        raise HostGuardConfigError(
            f"hosting.native.forbidden_roots must be a list of at most {MAX_FORBIDDEN_ROOTS} paths")
    roots = []
    for root in value:
        if (not isinstance(root, str) or not _PATH.fullmatch(root) or root == "/"
                or posixpath.normpath(root) != root
                or any(part in ("", ".", "..") for part in root.split("/")[1:])):
            raise HostGuardConfigError(
                "hosting.native.forbidden_roots entries must be normalised absolute paths other than /")
        roots.append(root)
    return tuple(dict.fromkeys(roots))


def normalize_guard_check(value: object) -> tuple[str, ...]:
    if (not isinstance(value, (list, tuple)) or not value or len(value) > MAX_GUARD_ARGS
            or any(not isinstance(arg, str) or not _ARG.fullmatch(arg) for arg in value)):
        raise HostGuardConfigError(
            "hosting.site_baseline.guard_check must be a nonempty argv list of plain arguments")
    program = value[0]
    if not _PATH.fullmatch(program) or posixpath.normpath(program) != program:
        raise HostGuardConfigError(
            "hosting.site_baseline.guard_check must start with an absolute program path")
    return tuple(value)


def machine_forbidden_roots(config: Mapping | None) -> tuple[str, ...]:
    block = _block(config, "native")
    if block is None or block.get("forbidden_roots") is None:
        return DEFAULT_FORBIDDEN_ROOTS
    return normalize_forbidden_roots(block["forbidden_roots"])


def machine_guard_check(config: Mapping | None) -> tuple[str, ...]:
    block = _block(config, "site_baseline")
    if block is None or block.get("guard_check") is None:
        return DEFAULT_GUARD_CHECK
    return normalize_guard_check(block["guard_check"])


def _host_config() -> Mapping | None:
    """This host's ``sandbox.local.yml``; None when it does not exist."""
    from sandbox.config.local_file import LocalConfigError, read_local_config
    try:
        return read_local_config()
    except LocalConfigError as exc:
        raise HostGuardConfigError(str(exc)) from None


def host_forbidden_roots() -> tuple[str, ...]:
    """``hosting.native.forbidden_roots`` from this host's machine config."""
    return machine_forbidden_roots(_host_config())


def host_guard_check() -> tuple[str, ...]:
    """``hosting.site_baseline.guard_check`` from this host's machine config."""
    return machine_guard_check(_host_config())
