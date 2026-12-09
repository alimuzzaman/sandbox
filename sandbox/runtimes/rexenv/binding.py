"""The durable link between a Sandbox instance and its RexEnv site.

The binding lives in Sandbox's own instance block (docs/research/rexenv-runtime.md
section 5). It is written as *pending* before ``rex site create`` runs, so a
crash between create and readback leaves a record that
``reconcile_pending_binding`` can finish by listing sites by exact native
name. Nothing here reads or writes Miu's records or the setup repository's
disposable list.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
import os
import re
from urllib.parse import urlsplit

# Host loopback port forwarded into the namespace's nginx (18088).
HOST_HTTP_PORT = 28088
NATIVE_SUFFIX = ".rex"
SERVERS = ("nginx",)

_INSTANCE_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,52}[a-z0-9])?")
NATIVE_NAME_RE = re.compile(r"sb-[a-z0-9](?:[a-z0-9-]{0,52}[a-z0-9])?\.rex")
_PHP_RE = re.compile(r"(?:7\.4|8\.[0-5])")
_OPERATION_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_SITE_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_HOST_RE = re.compile(r"[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?")


class BindingError(ValueError):
    """A binding or site listing failed validation; ``code`` is stable."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def native_name(instance: str) -> str:
    """``sb-<instance>.rex``: the only site names this Sandbox may manage."""
    if not isinstance(instance, str) or not _INSTANCE_RE.fullmatch(instance):
        raise BindingError("invalid_instance", f"instance name {instance!r} is not usable "
                           "for a RexEnv site")
    return f"sb-{instance}{NATIVE_SUFFIX}"


def is_native_name(value: object) -> bool:
    return isinstance(value, str) and bool(NATIVE_NAME_RE.fullmatch(value))


def canonical_url(instance: str, exposed_host: str | None = None) -> str:
    """The one URL a site is pinned to (section 6).

    Exposed sites use their front-door name over HTTPS; unexposed sites use
    ``http://<instance>.localhost:28088``, which resolves to loopback on the host.
    """
    native_name(instance)
    if exposed_host is None:
        return f"http://{instance}.localhost:{HOST_HTTP_PORT}"
    host = exposed_host.lower() if isinstance(exposed_host, str) else ""
    if not _HOST_RE.fullmatch(host) or "." not in host or ".." in host:
        raise BindingError("invalid_host", "exposed host is not a valid DNS name")
    return f"https://{host}"


def url_host(url: str) -> str:
    """The host name (no port) a canonical URL is served under."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if parts.scheme not in {"http", "https"} or not _HOST_RE.fullmatch(host):
        raise BindingError("invalid_url", "canonical URL is invalid")
    return host


def _site_id(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise BindingError("invalid_binding", "site id is invalid")
    if isinstance(value, int):
        value = str(value)
    if not isinstance(value, str) or not _SITE_ID_RE.fullmatch(value):
        raise BindingError("invalid_binding", "site id is invalid")
    return value


def _docroot(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or "\x00" in value or not os.path.isabs(value) \
            or os.path.normpath(value) != value or value == os.sep:
        raise BindingError("invalid_binding", "docroot is invalid")
    return value


def managed_docroot(row: Mapping) -> str | None:
    """The docroot of a listed site when RexEnv manages it, else None.

    A ``--path`` site (``docrootManaged`` false) points at a folder RexEnv
    neither installed into nor deletes, so it is never adopted. Never raises:
    a malformed path must not keep a created site from being bound or deleted.
    """
    path = row.get("path")
    if row.get("docrootManaged") is not True or not isinstance(path, str):
        return None
    trimmed = path.rstrip("/") or path
    try:
        return _docroot(trimmed)
    except BindingError:
        return None


@dataclass(frozen=True)
class RexEnvBinding:
    native_name: str
    canonical_url: str
    php_version: str
    site_id: str | None = None
    generation: int = 1
    server: str = "nginx"
    pending_operation_id: str | None = None
    # The folder RexEnv created and serves for this site (``site list`` path).
    docroot: str | None = None

    def __post_init__(self) -> None:
        if not is_native_name(self.native_name):
            raise BindingError("invalid_binding", "native name is invalid")
        url_host(self.canonical_url)
        if not isinstance(self.php_version, str) or not _PHP_RE.fullmatch(self.php_version):
            raise BindingError("invalid_binding", "PHP version is invalid")
        object.__setattr__(self, "site_id", _site_id(self.site_id))
        object.__setattr__(self, "docroot", _docroot(self.docroot))
        if isinstance(self.generation, bool) or not isinstance(self.generation, int) \
                or self.generation < 1:
            raise BindingError("invalid_binding", "generation is invalid")
        if self.server not in SERVERS:
            raise BindingError("invalid_binding", "server is invalid")
        if self.pending_operation_id is not None and (
                not isinstance(self.pending_operation_id, str)
                or not _OPERATION_RE.fullmatch(self.pending_operation_id)):
            raise BindingError("invalid_binding", "pending operation id is invalid")
        if self.site_id is None and self.pending_operation_id is None:
            raise BindingError("invalid_binding", "an unbound binding needs its operation id")

    @property
    def pending(self) -> bool:
        """No RexEnv site id yet: create has not been confirmed."""
        return self.site_id is None

    @property
    def provisioning(self) -> bool:
        """Bound, but the steps after create have not all finished."""
        return self.site_id is not None and self.pending_operation_id is not None

    def bound(self, site_id: object) -> "RexEnvBinding":
        """Record the site id; the operation id stays until provisioning settles."""
        return replace(self, site_id=_site_id(site_id))

    def settled(self) -> "RexEnvBinding":
        return replace(self.require_bound(), pending_operation_id=None)

    def require_bound(self) -> "RexEnvBinding":
        if self.pending:
            raise BindingError("binding_pending", f"RexEnv site {self.native_name} is not "
                               "bound yet; run ensure to finish creating it")
        return self

    def to_dict(self) -> dict:
        return {"native_name": self.native_name, "site_id": self.site_id,
                "generation": self.generation, "canonical_url": self.canonical_url,
                "php_version": self.php_version, "server": self.server,
                "pending_operation_id": self.pending_operation_id,
                "docroot": self.docroot}

    @classmethod
    def from_dict(cls, value: object) -> "RexEnvBinding":
        """Parse a stored binding; unknown keys are refused, not dropped."""
        if not isinstance(value, Mapping):
            raise BindingError("invalid_binding", "binding must be a mapping")
        allowed = {"native_name", "site_id", "generation", "canonical_url",
                   "php_version", "server", "pending_operation_id", "docroot"}
        unknown = set(value) - allowed
        if unknown:
            raise BindingError("invalid_binding", f"binding has unknown keys: {sorted(unknown)}")
        try:
            return cls(**{key: value[key] for key in allowed if key in value})
        except TypeError as exc:
            raise BindingError("invalid_binding", "binding is incomplete") from exc


def pending_binding(instance: str, *, php_version: str, canonical: str,
                    operation_id: str, generation: int = 1,
                    server: str = "nginx") -> RexEnvBinding:
    return RexEnvBinding(native_name=native_name(instance), canonical_url=canonical,
                         php_version=php_version, generation=generation, server=server,
                         pending_operation_id=operation_id)


def _site_rows(reply: object) -> list[Mapping]:
    rows = reply.get("sites") if isinstance(reply, Mapping) else reply
    if not isinstance(rows, list) or not all(isinstance(row, Mapping) for row in rows):
        raise BindingError("rexenv_bad_reply", "rex site list did not return a list of sites")
    return rows


def _row_names(row: Mapping) -> set[str]:
    return {row[key] for key in ("name", "domain") if isinstance(row.get(key), str)}


def matching_sites(reply: object, name: str) -> list[dict]:
    """Rows of a ``rex site list`` reply whose name or domain is exactly ``name``."""
    if not is_native_name(name):
        raise BindingError("invalid_binding", "native name is invalid")
    return [{"site_id": _site_id(row.get("id")), "row": dict(row)}
            for row in _site_rows(reply) if name in _row_names(row)]


def site_with_id(reply: object, site_id: str) -> list[dict]:
    """Rows of a ``rex site list`` reply carrying ``site_id``, whatever their name."""
    return [dict(row) for row in _site_rows(reply)
            if row.get("id") is not None and not isinstance(row.get("id"), bool)
            and str(row.get("id")) == site_id]


def list_sites(client) -> object:
    return client.rex("site", "list")


def reconcile_pending_binding(client, binding: RexEnvBinding, *,
                              reply: object = None) -> RexEnvBinding:
    """Finish a pending binding from the live site list.

    A bound binding is returned unchanged. A pending one is bound when exactly
    one site has its native name, stays pending when none does (create has not
    happened), and refuses when several do or the match has no id. The match's
    managed docroot is recorded, since RexEnv chose it (see ``managed_docroot``).
    """
    if not binding.pending:
        return binding
    rows = matching_sites(list_sites(client) if reply is None else reply,
                          binding.native_name)
    if not rows:
        return binding
    if len(rows) > 1:
        raise BindingError("site_ambiguous", f"{len(rows)} RexEnv sites are named "
                           f"{binding.native_name}; refusing to guess")
    if rows[0]["site_id"] is None:
        raise BindingError("rexenv_bad_reply", f"RexEnv site {binding.native_name} has no id")
    bound = binding.bound(rows[0]["site_id"])
    if bound.docroot is None:
        bound = replace(bound, docroot=managed_docroot(rows[0]["row"]))
    return bound
