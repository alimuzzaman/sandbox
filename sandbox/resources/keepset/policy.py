"""Pure keep-set policy (spec 090): what to keep, what Sandbox owns, what goes.

No I/O. Every decision below is made from evidence handed in by
:mod:`sandbox.resources.keepset.evidence`, so each rule is unit testable
without a host. Deny by default:

* removal needs affirmative Sandbox ownership (Sandbox root, Sandbox compose
  label, or the dedicated-host rule backed by readable co-tenant
  declarations); everything else is reported as unknown ownership and kept;
* any keep reason (container use, hosted site, pin, co-tenant, open by a
  process, recent activity, unknown activity) keeps an item;
* the build cache is exempt from the idle window and trimmed least recently
  used first down to the cap, only when its ownership is affirmative.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import fnmatch
import hashlib
import json
import re
from typing import Any, Iterable, Mapping, Sequence

from ..reclaim import (
    KeepSetContext,
    ReclaimPolicyError,
    WORKSPACE_VOLUME_PATTERN,
    parse_duration,
)
from ..workspace_teardown import owns_compose_project

DEFAULT_IDLE_WINDOW_SECONDS = 24 * 3600
DEFAULT_BUILD_CACHE_CAP = 10 * 10**9
# Shortest idle age the dirty deploy-src opt-in accepts.
MIN_REAP_DIRTY_DEPLOY_SRC_SECONDS = 24 * 3600
LEGACY_GLOB_REPORT_RUNS = 7
# Login sessions, agents and editors keep sockets and state under these.
SESSION_TMP_PREFIXES = (".", "tmux-", "ssh-", "systemd-", "snap-", "pyright", "vscode",
                        "claude-", "codex-")
MODES = ("legacy", "keep_set")

# Bounded record lists: a run record is capped at 64 KiB on the host.
RECORD_TOP = 15

_ANONYMOUS_VOLUME = re.compile(r"^[0-9a-f]{64}$")
_ANONYMOUS_LABELS = frozenset({"com.docker.volume.anonymous"})
_SIZE = re.compile(r"^\s*(?P<amount>[0-9]+(?:\.[0-9]+)?)\s*(?P<unit>[KMGT]?i?B?)\s*$", re.IGNORECASE)
_SIZE_UNITS = {
    "": 1, "B": 1,
    "K": 10**3, "KB": 10**3, "KIB": 2**10, "KI": 2**10,
    "M": 10**6, "MB": 10**6, "MIB": 2**20, "MI": 2**20,
    "G": 10**9, "GB": 10**9, "GIB": 2**30, "GI": 2**30,
    "T": 10**12, "TB": 10**12, "TIB": 2**40, "TI": 2**40,
}
_COTENANT_FIELDS = (
    "tmp_globs", "docker_labels", "image_repos", "container_globs",
    "network_names", "compose_projects", "volume_globs", "paths",
)
_COTENANT_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


class KeepSetPolicyError(ValueError):
    def __init__(self, message: str, code: str = "cleanup_policy_invalid") -> None:
        super().__init__(message)
        self.code = code


# --------------------------------------------------------------------------
# host cleanup policy
# --------------------------------------------------------------------------

def parse_size(value: Any) -> int:
    """Bytes for ``10GB`` (decimal), ``10GiB`` (binary) or a plain integer."""
    if isinstance(value, bool):
        raise KeepSetPolicyError("size must be like 10GB", "invalid_size")
    if isinstance(value, int):
        if value < 0:
            raise KeepSetPolicyError("size must not be negative", "invalid_size")
        return value
    if not isinstance(value, str):
        raise KeepSetPolicyError("size must be like 10GB", "invalid_size")
    match = _SIZE.fullmatch(value)
    if match is None:
        raise KeepSetPolicyError("size must be like 10GB", "invalid_size")
    unit = match.group("unit").upper()
    if unit not in _SIZE_UNITS:
        raise KeepSetPolicyError("size must be like 10GB", "invalid_size")
    return int(float(match.group("amount")) * _SIZE_UNITS[unit])


def _glob_match(value: str, patterns: Iterable[str]) -> bool:
    return any(fnmatch.fnmatchcase(value, pattern) for pattern in patterns)


def _label_match(labels: Mapping[str, Any], declared: Iterable[str]) -> bool:
    for item in declared:
        key, sep, expected = item.partition("=")
        if key not in labels:
            continue
        if not sep or str(labels.get(key)) == expected:
            return True
    return False


@dataclass(frozen=True)
class CoTenant:
    name: str
    tmp_globs: tuple[str, ...] = ()
    docker_labels: tuple[str, ...] = ()
    image_repos: tuple[str, ...] = ()
    container_globs: tuple[str, ...] = ()
    network_names: tuple[str, ...] = ()
    compose_projects: tuple[str, ...] = ()
    volume_globs: tuple[str, ...] = ()
    paths: tuple[str, ...] = ()
    build_cache: bool = False

    def matches_labels(self, labels: Mapping[str, Any] | None) -> bool:
        labels = labels or {}
        project = labels.get("com.docker.compose.project")
        if isinstance(project, str) and project in self.compose_projects:
            return True
        return _label_match(labels, self.docker_labels)

    def matches_image(self, repo: str, labels: Mapping[str, Any] | None) -> bool:
        return (bool(repo) and _glob_match(repo, self.image_repos)) or self.matches_labels(labels)

    def matches_volume(self, name: str, labels: Mapping[str, Any] | None) -> bool:
        return _glob_match(name, self.volume_globs) or self.matches_labels(labels)

    def matches_tmp(self, name: str, path: str) -> bool:
        return _glob_match(name, self.tmp_globs) or any(
            path == root or path.startswith(root.rstrip("/") + "/") for root in self.paths)

    def to_dict(self) -> dict:
        return {"name": self.name, **{key: list(getattr(self, key)) for key in _COTENANT_FIELDS},
                "build_cache": self.build_cache}


@dataclass(frozen=True)
class HostCleanupPolicy:
    mode: str = "legacy"
    idle_window_seconds: int = DEFAULT_IDLE_WINDOW_SECONDS
    build_cache_cap_bytes: int = DEFAULT_BUILD_CACHE_CAP
    dedicated: bool = False
    cotenants: tuple[CoTenant, ...] = ()
    declarations_available: bool = False
    errors: tuple[str, ...] = ()
    # Opt-in, off by default: a deploy-src checkout whose only change is
    # uncommitted files may go once idle this long (see routine._git_keep).
    reap_dirty_deploy_src_after_seconds: int | None = None

    @property
    def keep_set(self) -> bool:
        return self.mode == "keep_set"

    @property
    def valid(self) -> bool:
        return not self.errors

    @property
    def dedicated_ownership(self) -> bool:
        """The dedicated-host rule grants ownership only with readable declarations."""
        return self.dedicated and self.declarations_available

    def cotenant_for_volume(self, name: str, labels) -> str | None:
        return next((c.name for c in self.cotenants if c.matches_volume(name, labels)), None)

    def cotenant_for_image(self, repo: str, labels) -> str | None:
        return next((c.name for c in self.cotenants if c.matches_image(repo, labels)), None)

    def cotenant_for_tmp(self, name: str, path: str) -> str | None:
        return next((c.name for c in self.cotenants if c.matches_tmp(name, path)), None)

    def cotenant_for_container(self, name: str, labels) -> str | None:
        return next((c.name for c in self.cotenants
                     if _glob_match(name, c.container_globs) or c.matches_labels(labels)), None)

    def cotenant_for_network(self, name: str, labels) -> str | None:
        return next((c.name for c in self.cotenants
                     if _glob_match(name, c.network_names) or c.matches_labels(labels)), None)

    def to_dict(self) -> dict:
        return {
            "mode": self.mode,
            "idle_window_seconds": self.idle_window_seconds,
            "build_cache_cap_bytes": self.build_cache_cap_bytes,
            "dedicated": self.dedicated,
            "declarations_available": self.declarations_available,
            "cotenants": [item.name for item in self.cotenants],
            "reap_dirty_deploy_src_after_seconds": self.reap_dirty_deploy_src_after_seconds,
            "errors": list(self.errors),
        }


def _string_list(value: Any, field_name: str, errors: list[str]) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
        errors.append(f"cotenant {field_name} must be a list of non-empty strings")
        return ()
    return tuple(value)


def _parse_cotenants(raw: Any) -> tuple[tuple[CoTenant, ...], bool]:
    """Return ``(cotenants, readable)``; any malformed entry makes them unreadable."""
    if not isinstance(raw, list):
        return (), False
    parsed: list[CoTenant] = []
    for item in raw:
        if not isinstance(item, Mapping):
            return (), False
        name = item.get("name")
        if not isinstance(name, str) or not _COTENANT_NAME.fullmatch(name):
            return (), False
        unknown = set(item) - {"name", "build_cache", *_COTENANT_FIELDS}
        if unknown:
            return (), False
        errors: list[str] = []
        values = {key: _string_list(item.get(key), key, errors) for key in _COTENANT_FIELDS}
        build_cache = item.get("build_cache", False)
        if errors or not isinstance(build_cache, bool):
            return (), False
        parsed.append(CoTenant(name=name, build_cache=build_cache, **values))
    return tuple(parsed), True


def parse_policy(host_config: Mapping[str, Any] | None) -> HostCleanupPolicy:
    """Read ``resources.cleanup_policy`` from host config; never raises.

    Absent (or ``mode: legacy``) keeps today's routine byte for byte. An
    unknown mode or an invalid value is reported in ``errors`` and the routine
    refuses its general passes rather than guessing.
    """
    resources = (host_config or {}).get("resources") if isinstance(host_config, Mapping) else None
    raw = resources.get("cleanup_policy") if isinstance(resources, Mapping) else None
    if raw is None:
        return HostCleanupPolicy()
    if not isinstance(raw, Mapping):
        return HostCleanupPolicy(mode="invalid", errors=("cleanup_policy must be a mapping",))
    errors: list[str] = []
    mode = raw.get("mode", "legacy")
    if mode not in MODES:
        errors.append("cleanup_policy.mode must be legacy or keep_set")
        mode = "invalid"
    window = DEFAULT_IDLE_WINDOW_SECONDS
    if raw.get("idle_window") is not None:
        try:
            window = parse_duration(raw.get("idle_window"))
        except ReclaimPolicyError:
            errors.append("cleanup_policy.idle_window must be a duration like 24h")
    cap = DEFAULT_BUILD_CACHE_CAP
    if raw.get("build_cache_cap") is not None:
        try:
            cap = parse_size(raw.get("build_cache_cap"))
        except KeepSetPolicyError:
            errors.append("cleanup_policy.build_cache_cap must be a size like 10GB")
    reap_dirty: int | None = None
    if raw.get("reap_dirty_deploy_src_after") is not None:
        try:
            reap_dirty = parse_duration(raw.get("reap_dirty_deploy_src_after"))
        except ReclaimPolicyError:
            reap_dirty = None
        if reap_dirty is None or reap_dirty < MIN_REAP_DIRTY_DEPLOY_SRC_SECONDS:
            errors.append("cleanup_policy.reap_dirty_deploy_src_after must be a duration >= 24h, like 7d")
            reap_dirty = None
    dedicated = raw.get("dedicated", False)
    if not isinstance(dedicated, bool):
        errors.append("cleanup_policy.dedicated must be true or false")
        dedicated = False
    cotenants, readable = _parse_cotenants(raw.get("cotenants"))
    return HostCleanupPolicy(
        mode=mode, idle_window_seconds=window, build_cache_cap_bytes=cap,
        dedicated=dedicated, cotenants=cotenants,
        # FR-004: missing or malformed declarations disable the dedicated-host
        # rule everywhere; they never invalidate the rest of the policy.
        declarations_available=bool(dedicated and readable),
        errors=tuple(errors),
        reap_dirty_deploy_src_after_seconds=reap_dirty,
    )


# --------------------------------------------------------------------------
# items, identity, ownership
# --------------------------------------------------------------------------

def evidence_digest(*parts: Any) -> str:
    canonical = json.dumps(parts, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()[:32]


@dataclass(frozen=True)
class KeepSetItem:
    kind: str                 # volume | image | build_cache | tmp | hosted_source | worktree | container
    #                           | admission_lock | orphan_wp_dir | orphan_follow_work | expired_plan
    locator: str
    owner: str                # sandbox | cotenant | unknown
    basis: str                # ownership basis or unknown reason
    decision: str             # remove | keep
    reason: str               # keep reason, or the removal reason
    bytes: int | None = None
    digest: str = ""
    category: str = ""
    extra: Mapping[str, Any] = field(default_factory=dict)

    @property
    def identity(self) -> str:
        return f"{self.kind}:{self.locator}"

    @property
    def size_state(self) -> str:
        return "measured" if isinstance(self.bytes, int) else "unmeasured"

    def to_dict(self) -> dict:
        return {
            "identity": self.identity, "kind": self.kind, "locator": self.locator,
            "owner": self.owner, "basis": self.basis, "decision": self.decision,
            "reason": self.reason, "bytes": self.bytes, "size_state": self.size_state,
            "digest": self.digest, "category": self.category or self.kind,
            **({"extra": dict(self.extra)} if self.extra else {}),
        }


def sandbox_project(labels: Mapping[str, Any] | None) -> str | None:
    """The Sandbox compose project an object is labelled with, if any."""
    if not isinstance(labels, Mapping):
        return None
    project = labels.get("com.docker.compose.project")
    working = str(labels.get("com.docker.compose.project.working_dir") or "")
    if isinstance(project, str) and project and (
        project.startswith("sandbox-") or "/sandbox/" in working or working.endswith("/sandbox")
    ):
        return project
    return None


def is_hosted_project(project: Any) -> bool:
    return isinstance(project, str) and project.startswith("sandbox-host-")


def is_anonymous_volume(name: str, labels: Mapping[str, Any] | None) -> bool:
    keys = set((labels or {}).keys())
    return bool(_ANONYMOUS_VOLUME.fullmatch(name)) and keys <= _ANONYMOUS_LABELS


def _dedicated_verdict(policy: HostCleanupPolicy) -> tuple[str, str]:
    if policy.dedicated_ownership:
        return "sandbox", "dedicated_host"
    if policy.dedicated:
        return "unknown", "declarations_unavailable"
    return "unknown", "host_not_dedicated"


def volume_ownership(volume: Mapping[str, Any], policy: HostCleanupPolicy) -> tuple[str, str, str | None]:
    name = str(volume.get("name") or "")
    labels = volume.get("labels") or {}
    cotenant = policy.cotenant_for_volume(name, labels)
    if cotenant:
        return "cotenant", "cotenant_declared", cotenant
    if sandbox_project(labels):
        return "sandbox", "sandbox_label", None
    # Docker 29 labels every anonymous volume com.docker.volume.anonymous="";
    # only other labels make it someone else's (xspeed-dev: 1,805 volumes).
    if is_anonymous_volume(name, labels):
        owner, basis = _dedicated_verdict(policy)
        return owner, basis, None
    if set(labels) - _ANONYMOUS_LABELS:
        return "unknown", "foreign_labels", None
    return "unknown", "unlabelled_named_volume", None


def image_ownership(image: Mapping[str, Any], repo: str, policy: HostCleanupPolicy) -> tuple[str, str, str | None]:
    labels = image.get("labels") or {}
    cotenant = policy.cotenant_for_image(repo, labels)
    if cotenant:
        return "cotenant", "cotenant_declared", cotenant
    if sandbox_project(labels) or any(str(key).startswith("sandbox.") for key in labels):
        return "sandbox", "sandbox_label", None
    if not image.get("repo_tags"):
        owner, basis = _dedicated_verdict(policy)
        return owner, basis, None
    return "unknown", "unlabelled_image", None


def tmp_ownership(item: Mapping[str, Any], policy: HostCleanupPolicy) -> tuple[str, str, str | None]:
    cotenant = policy.cotenant_for_tmp(str(item.get("name") or ""), str(item.get("path") or ""))
    if cotenant:
        return "cotenant", "cotenant_declared", cotenant
    owner, basis = _dedicated_verdict(policy)
    return owner, basis, None


# --------------------------------------------------------------------------
# selection
# --------------------------------------------------------------------------

def _recent(stamp: float | None, now: float, window: int) -> str | None:
    if stamp is None:
        return "activity_unknown"
    # Clock skew or a future timestamp is treated as recent.
    if stamp > now or now - stamp < window:
        return "recent"
    return None


def _pinned(pins: Mapping[str, Any], *names: str) -> bool:
    return any(name and name in pins for name in names)


def _container_volume_refs(containers: Sequence[Mapping[str, Any]]) -> set[str]:
    refs: set[str] = set()
    for container in containers:
        for mount in container.get("mounts") or ():
            if mount.get("type") == "volume" and mount.get("name"):
                refs.add(str(mount["name"]))
    return refs


def _container_image_ids(containers: Sequence[Mapping[str, Any]]) -> set[str]:
    return {str(item.get("image_id")) for item in containers if item.get("image_id")}


def _container_image_refs(containers: Sequence[Mapping[str, Any]]) -> set[str]:
    return {str(item.get("image_ref")) for item in containers if item.get("image_ref")}


def package_volume_keep(name: str, labels: Mapping[str, Any] | None, users: Iterable[str],
                        policy: HostCleanupPolicy, pins: Mapping[str, Any]) -> str | None:
    """Why a workspace package volume (``WORKSPACE_VOLUME_PATTERN``) must stay.

    The same ownership, label, co-tenant, pin and attachment rules as a
    host-local volume removal: a pin (by name or ``volume:<name>``), a
    declared co-tenant, any container that uses it, or labels that do not
    say it is this Sandbox Compose project's own volume keep it.
    """
    labels = labels if isinstance(labels, Mapping) else {}
    if _pinned(pins, name, f"volume:{name}", f"stack_volume:{name}"):
        return "pinned"
    if policy.cotenant_for_volume(name, labels):
        return "cotenant"
    if any(users):
        return "container_use"
    project = labels.get("com.docker.compose.project")
    if (not isinstance(project, str) or not project.startswith("sandbox-")
            or is_hosted_project(project) or not name.startswith(project + "_")
            or labels.get("com.docker.compose.volume") != name[len(project) + 1:]):
        return "unknown_ownership"
    return None


def package_volume_idle_keep(created_at: Any, data_mtime: Any, now: float,
                             window: int) -> str | None:
    """Why an orphan workspace package volume is not provably idle.

    ``CreatedAt`` is required: without it the volume may have been created a
    moment ago under a reused name (``activity_unknown``). The newest of the
    creation time and, when measured, the data directory's mtime must be
    older than the idle window (``recent`` otherwise, a future stamp too).
    """
    def number(value: Any) -> bool:
        return isinstance(value, (int, float)) and not isinstance(value, bool)

    if not number(created_at):
        return "activity_unknown"
    latest = max([created_at] + ([data_mtime] if number(data_mtime) else []))
    return _recent(latest, now, window)


def package_volume_evidence(row: Mapping[str, Any] | None) -> str | None:
    """Digest binding an approved package volume to the object the plan saw.

    ``CreatedAt``, labels and mountpoint: a volume removed and created again
    under the same name differs in at least its creation time, so it is
    ``changed``, never the approved one. None when no evidence is known.
    """
    if not isinstance(row, Mapping):
        return None
    labels = row.get("labels") if isinstance(row.get("labels"), Mapping) else {}
    return evidence_digest(row.get("created_at"), sorted((str(k), str(v)) for k, v in labels.items()),
                           str(row.get("mountpoint") or ""))


def select_volumes(volumes, containers, policy: HostCleanupPolicy, *, now: float,
                   pins: Mapping[str, Any], present_entries: Iterable[str]) -> list[KeepSetItem]:
    attached = _container_volume_refs(containers)
    present = tuple(present_entries)
    items: list[KeepSetItem] = []
    for volume in volumes:
        name = str(volume.get("name") or "")
        if not name:
            continue
        labels = volume.get("labels") or {}
        project = (labels.get("com.docker.compose.project")
                   if isinstance(labels, Mapping) else None)
        owner, basis, cotenant = volume_ownership(volume, policy)
        size = volume.get("size_bytes")
        size = size if isinstance(size, int) and not isinstance(size, bool) else None
        digest = evidence_digest(volume.get("created_at"), sorted((labels or {}).items()))
        keep = None
        if WORKSPACE_VOLUME_PATTERN.fullmatch(name):
            # Workspace package volumes stay on the probe executor's path.
            keep = "probe_workspace_volume"
        elif owner == "cotenant":
            keep = "cotenant"
        elif _pinned(pins, name):
            keep = "pinned"
        elif name in attached:
            keep = "container_use"
        elif name.startswith("sandbox-host-") or is_hosted_project(project):
            keep = "hosted_site"
        elif owner == "sandbox" and basis == "sandbox_label":
            project = str(project or "")
            if any(owns_compose_project(entry, project) for entry in present):
                keep = "owning_checkout_present"
            elif "-workspace-" not in project and not _ANONYMOUS_VOLUME.fullmatch(name):
                # Registered instances and other Sandbox stacks own their named
                # data; an unattached anonymous volume is never reattached.
                keep = "sandbox_project_volume"
        if keep is None:
            stamps = [value for value in (volume.get("created_at"), volume.get("data_mtime"))
                      if isinstance(value, (int, float)) and not isinstance(value, bool)]
            keep = _recent(max(stamps) if stamps else None, now, policy.idle_window_seconds)
        if keep is None and owner != "sandbox":
            keep = "unknown_ownership"
        items.append(KeepSetItem(
            "volume", name, owner, basis, "keep" if keep else "remove",
            keep or ("anonymous_volume_idle" if basis == "dedicated_host" else "orphan_workspace_volume"),
            size, digest, "volumes",
            {"cotenant": cotenant} if cotenant else {},
        ))
    return items


def hosted_image_keep(locator: str, tagged: bool, hosted_image_refs: Iterable[str],
                      hosted_config_complete: bool) -> str | None:
    """Why a registered hosted site's Compose files keep this image reference.

    ``hosted_site_image`` when a hosted site names it (a pinned tag, a bare
    repository, or a ``${VAR}`` pattern), ``hosted_configuration_unreadable``
    when those files could not all be read. Used at planning and again, with
    freshly read references, right before a tag is removed.
    """
    configured = set(hosted_image_refs)
    configured_repos = {ref.split("@", 1)[0].rsplit(":", 1)[0] if ":" in ref.split("/")[-1] else ref
                        for ref in configured if "${" in ref or ":" not in ref.split("/")[-1]}
    repo = locator.rsplit(":", 1)[0] if tagged and ":" in locator.split("/")[-1] else (
        locator if tagged else "")
    if tagged and (locator in configured or repo in configured_repos
                   or any(_glob_match(locator, [ref.replace("${", "*").split("}")[0] + "*"])
                          for ref in configured if "${" in ref)):
        return "hosted_site_image"
    if not hosted_config_complete:
        return "hosted_configuration_unreadable"
    return None


def select_images(images, containers, policy: HostCleanupPolicy, *, now: float,
                  pins: Mapping[str, Any], hosted_image_refs: Iterable[str],
                  hosted_config_complete: bool) -> list[KeepSetItem]:
    used_ids = _container_image_ids(containers)
    used_refs = _container_image_refs(containers)
    configured = frozenset(hosted_image_refs)
    items: list[KeepSetItem] = []
    for image in images:
        image_id = str(image.get("id") or "")
        if not image_id:
            continue
        tags = [str(tag) for tag in image.get("repo_tags") or () if tag and tag != "<none>:<none>"]
        labels = image.get("labels") or {}
        listed = image.get("size_bytes")
        listed = listed if isinstance(listed, int) and not isinstance(listed, bool) else None
        unique = image.get("unique_bytes")
        # Bytes are what removal frees: the engine's unique size when known.
        size = unique if isinstance(unique, int) and not isinstance(unique, bool) else listed
        created = image.get("created")
        locators = tags or [image_id]
        for locator in locators:
            repo = locator.rsplit(":", 1)[0] if tags and ":" in locator.split("/")[-1] else (
                locator if tags else "")
            owner, basis, cotenant = image_ownership(image, repo, policy)
            keep = None
            if owner == "cotenant":
                keep = "cotenant"
            elif image_id in used_ids or locator in used_refs:
                keep = "container_use"
            elif _pinned(pins, locator, repo):
                keep = "pinned"
            elif is_hosted_project((labels or {}).get("com.docker.compose.project")):
                keep = "hosted_site"
            else:
                keep = hosted_image_keep(locator, bool(tags), configured, hosted_config_complete)
            if keep is None:
                keep = _recent(created, now, policy.idle_window_seconds)
            if keep is None and owner != "sandbox":
                keep = "unknown_ownership"
            items.append(KeepSetItem(
                "image", locator, owner, basis, "keep" if keep else "remove",
                keep or ("dangling_image_idle" if not tags else "unused_image_tag"),
                # A tag shares its image's bytes; only the last tag frees them.
                size if len(locators) == 1 else None,
                evidence_digest(image_id, created), "docker_images",
                {k: v for k, v in (("image_id", image_id), ("cotenant", cotenant),
                                   ("tags", len(locators)), ("listed_bytes", listed)) if v},
            ))
    return items


def select_tmp(tmp_items, policy: HostCleanupPolicy, *, now: float, pins: Mapping[str, Any],
               in_use: Iterable[str]) -> list[KeepSetItem]:
    busy = set(in_use)
    items: list[KeepSetItem] = []
    for item in tmp_items:
        name = str(item.get("name") or "")
        path = str(item.get("path") or "")
        if not name or not path:
            continue
        owner, basis, cotenant = tmp_ownership(item, policy)
        keep = None
        if owner == "cotenant":
            keep = "cotenant"
        elif item.get("symlink"):
            keep = "symlink"
        elif item.get("special"):
            keep = "special_file"
        elif name.startswith(SESSION_TMP_PREFIXES):
            keep = "system_or_session"
        elif _pinned(pins, name, path):
            keep = "pinned"
        elif path in busy:
            keep = "in_use"
        elif item.get("walk_complete") is False:
            keep = "activity_unknown"
        if keep is None:
            keep = _recent(item.get("newest_mtime"), now, policy.idle_window_seconds)
        if keep is None and owner != "sandbox":
            keep = "unknown_ownership"
        size = item.get("size_bytes")
        size = size if isinstance(size, int) and not isinstance(size, bool) else None
        extra: dict[str, Any] = {"cotenant": cotenant} if cotenant else {}
        if all(isinstance(item.get(key), int) and not isinstance(item.get(key), bool)
               for key in ("device", "inode")):
            # The removal walk deletes only this (st_dev, st_ino).
            extra.update(device=item["device"], inode=item["inode"])
        items.append(KeepSetItem(
            "tmp", path, owner, basis, "keep" if keep else "remove", keep or "tmp_idle",
            size, evidence_digest(item.get("inode"), item.get("newest_mtime"), item.get("uid")),
            "tmp", extra,
        ))
    return items


def _inside(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip("/") + "/")


def hosted_source_keep(item: Mapping[str, Any], references: Mapping[str, Any],
                       containers: Sequence[Mapping[str, Any]], policy: HostCleanupPolicy, *,
                       now: float, pins: Mapping[str, Any], in_use: Iterable[str]) -> str | None:
    """Why ``deploy-src/hosts/<project>`` must stay, or None when it is an orphan.

    An orphan has no record anywhere (runtime directory, lifetime record,
    stack record, host state), no apply lease, no container using it, no
    process holding it, no pin or co-tenant claim, and has been idle for the
    whole window.
    """
    name, path = str(item.get("name") or ""), str(item.get("path") or "")
    if not name or not path:
        return "invalid_entry"
    if item.get("symlink"):
        return "symlink"
    if not item.get("is_dir"):
        return "not_a_directory"
    if any(_inside(path, root) or _inside(root, path) for c in policy.cotenants for root in c.paths):
        return "cotenant"
    if _pinned(pins, name, path, f"hosted_source:{path}"):
        return "pinned"
    if not references.get("complete"):
        return str(references.get("reason") or "hosted_references_unreadable")
    if references.get("all"):
        return str(references["all"])
    projects = references.get("projects") or {}
    if name in projects:
        return str(projects[name])
    if any(str(key).startswith(f"sandbox-host-{name}-") for key in references.get("invalid_records") or ()):
        return "lifetime_record_invalid"
    if any(str(lease).startswith(f"host-apply-{name}-") for lease in references.get("leases") or ()):
        return "active_apply"
    for container in containers:
        labels = container.get("labels") or {}
        project = str(labels.get("com.docker.compose.project") or "")
        working = str(labels.get("com.docker.compose.project.working_dir") or "")
        if project.startswith((f"sandbox-host-{name}-", f"sandbox-hostside-{name}-")):
            return "container_use"
        if working and _inside(working, path):
            return "container_use"
        for mount in container.get("mounts") or ():
            source = str((mount or {}).get("source") or "")
            if source and (_inside(source, path) or _inside(path, source)):
                return "container_use"
    busy = set(in_use)
    if path in busy:
        return "in_use"
    if item.get("walk_complete") is False:
        return "activity_unknown"
    return _recent(item.get("newest_mtime"), now, policy.idle_window_seconds)


def select_hosted_sources(sources: Mapping[str, Any] | None, references: Mapping[str, Any] | None,
                          containers: Sequence[Mapping[str, Any]], policy: HostCleanupPolicy, *,
                          now: float, pins: Mapping[str, Any], in_use: Iterable[str]) -> list[KeepSetItem]:
    if not sources or not sources.get("complete"):
        return []
    busy = frozenset(in_use)
    items: list[KeepSetItem] = []
    for item in sources.get("items") or ():
        path = str(item.get("path") or "")
        if not path:
            continue
        keep = hosted_source_keep(item, references or {}, containers, policy, now=now, pins=pins,
                                  in_use=busy)
        size = item.get("size_bytes")
        size = size if isinstance(size, int) and not isinstance(size, bool) else None
        items.append(KeepSetItem(
            "hosted_source", path, "sandbox", "sandbox_root", "keep" if keep else "remove",
            keep or "hosted_source_orphan", size,
            evidence_digest(item.get("inode"), item.get("newest_mtime"), item.get("uid")),
            "deployment_sources",
        ))
    return items


# --------------------------------------------------------------------------
# host-local orphans: admission locks, runtime/wp-*, follow work, plan files
# --------------------------------------------------------------------------

ORPHAN_KINDS = ("admission_lock", "orphan_wp_dir", "orphan_follow_work", "expired_plan")
# A plan file without a readable expiry is kept at least this long.
PLAN_MIN_AGE_SECONDS = 7 * 86400


def _number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _paths(item: Mapping[str, Any]) -> tuple[str, ...]:
    path = str(item.get("path") or "")
    canonical = str(item.get("canonical") or "")
    return tuple(dict.fromkeys(value for value in (path, canonical) if value))


def _cotenant_path(paths: Sequence[str], policy: HostCleanupPolicy) -> bool:
    return any(_inside(path, root) or _inside(root, path)
               for path in paths for c in policy.cotenants for root in c.paths)


def _container_path_use(paths: Sequence[str], containers: Sequence[Mapping[str, Any]]) -> bool:
    """A container (running or stopped) works in, or mounts, the path or a parent of it."""
    for container in containers:
        labels = container.get("labels") or {}
        working = str(labels.get("com.docker.compose.project.working_dir") or "")
        for path in paths:
            if working and _inside(working, path):
                return True
            for mount in container.get("mounts") or ():
                source = str((mount or {}).get("source") or "")
                if source and (_inside(source, path) or _inside(path, source)):
                    return True
    return False


def orphan_digest(kind: str, item: Mapping[str, Any]) -> str:
    """What binds an approval or a removal to the object the plan saw."""
    if kind in ("admission_lock", "expired_plan"):
        extra = (item.get("expires_at"), item.get("state")) if kind == "expired_plan" else ()
        return evidence_digest(item.get("device"), item.get("inode"), item.get("mtime"),
                               item.get("uid"), *extra)
    return evidence_digest(item.get("device"), item.get("inode"), item.get("newest_mtime"),
                           item.get("uid"))


def _common_keep(kind: str, item: Mapping[str, Any], policy: HostCleanupPolicy, *,
                 pins: Mapping[str, Any], in_use: Iterable[str], names: Iterable[str] = ()) -> str | None:
    paths = _paths(item)
    if not paths or not item.get("name"):
        return "invalid_entry"
    if item.get("symlink"):
        return "symlink"
    if _cotenant_path(paths, policy):
        return "cotenant"
    if _pinned(pins, str(item["name"]), *paths, f"{kind}:{paths[0]}", *names):
        return "pinned"
    busy = set(in_use)
    if any(path in busy for path in paths):
        return "in_use"
    return None


def admission_lock_keep(item: Mapping[str, Any], policy: HostCleanupPolicy, *, now: float,
                        pins: Mapping[str, Any], in_use: Iterable[str], uid: Any) -> str | None:
    """Why a ``deploy-src/.sandbox-admission-<digest>.lock`` stays.

    Removable only as this user's regular file whose digest no ``deploy-src``
    entry hashes to, idle for the window, unpinned and not open. A lock some
    process holds is caught at removal (``active_lock``).
    """
    keep = _common_keep("admission_lock", item, policy, pins=pins, in_use=in_use)
    if keep:
        return keep
    if not item.get("regular"):
        return "not_a_regular_file"
    if not _number(uid) or item.get("uid") != uid:
        return "not_owned"
    if item.get("has_matching_entry") is not False:
        return "checkout_present"
    return _recent(item.get("mtime"), now, policy.idle_window_seconds)


def orphan_wp_dir_keep(item: Mapping[str, Any], containers: Sequence[Mapping[str, Any]],
                       policy: HostCleanupPolicy, *, now: float, pins: Mapping[str, Any],
                       in_use: Iterable[str], registry_readable: bool, leases_readable: bool,
                       leases: Iterable[str]) -> str | None:
    """Why ``runtime/wp-<instance>`` stays: removable only when no record, container,
    process, lease, pin or co-tenant path refers to it and it has been idle."""
    instance = str(item.get("instance") or "")
    keep = _common_keep("orphan_wp_dir", item, policy, pins=pins, in_use=in_use,
                        names=(instance,) if instance else ())
    if keep:
        return keep
    if not item.get("is_dir"):
        return "not_a_directory"
    if not registry_readable or item.get("registered") is None:
        return "registry_unreadable"
    if item.get("registered"):
        return "registered_instance"
    if not leases_readable:
        return "lease_records_unreadable"
    if instance in set(leases) or str(item.get("name")) in set(leases):
        return "leased"
    if _container_path_use(_paths(item), containers):
        return "container_use"
    if item.get("walk_complete") is False:
        return "activity_unknown"
    return _recent(item.get("newest_mtime"), now, policy.idle_window_seconds)


def orphan_follow_work_keep(item: Mapping[str, Any], containers: Sequence[Mapping[str, Any]],
                            policy: HostCleanupPolicy, *, now: float, pins: Mapping[str, Any],
                            in_use: Iterable[str], follows_readable: bool) -> str | None:
    """Why ``runtime/hosting/follow/work/<name>`` stays: a declared follow, a held
    follow lock, a container or process, a pin, a co-tenant path or recent activity."""
    keep = _common_keep("orphan_follow_work", item, policy, pins=pins, in_use=in_use,
                        names=(f"follow:{item.get('name')}",))
    if keep:
        return keep
    if not item.get("is_dir"):
        return "not_a_directory"
    if not follows_readable or item.get("declared") is None:
        return "follows_unreadable"
    if item.get("declared"):
        return "follow_declared"
    if item.get("lock_held") is None:
        return "follow_lock_unreadable"
    if item.get("lock_held"):
        return "follow_lock_held"
    if _container_path_use(_paths(item), containers):
        return "container_use"
    if item.get("walk_complete") is False:
        return "activity_unknown"
    return _recent(item.get("newest_mtime"), now, policy.idle_window_seconds)


def expired_plan_keep(item: Mapping[str, Any], policy: HostCleanupPolicy, *, now: float,
                      pins: Mapping[str, Any], in_use: Iterable[str], uid: Any) -> str | None:
    """Why ``runtime/resource-plans/<file>.json`` stays.

    Removable as this user's regular file once its ``expires_at`` has
    passed, or, without a readable expiry, once it has been untouched for
    the longer of the idle window and seven days. A plan a cleanup is
    running (``in_progress``) stays.
    """
    keep = _common_keep("expired_plan", item, policy, pins=pins, in_use=in_use)
    if keep:
        return keep
    if not item.get("regular"):
        return "not_a_regular_file"
    if not _number(uid) or item.get("uid") != uid:
        return "not_owned"
    if item.get("state") == "in_progress":
        return "plan_in_progress"
    expires = item.get("expires_at")
    if _number(expires):
        return "unexpired" if expires > now else None
    return _recent(item.get("mtime"), now, max(policy.idle_window_seconds, PLAN_MIN_AGE_SECONDS))


_ORPHAN_REMOVAL_REASON = {
    "admission_lock": ("admission_lock_orphan", "deployment_sources"),
    "orphan_wp_dir": ("wp_dir_unregistered", "runtime"),
    "orphan_follow_work": ("follow_work_orphan", "runtime"),
    "expired_plan": ("plan_expired", "runtime"),
}


def orphan_item(kind: str, item: Mapping[str, Any], keep: str | None) -> KeepSetItem:
    reason, category = _ORPHAN_REMOVAL_REASON[kind]
    size = item.get("size_bytes")
    size = size if isinstance(size, int) and not isinstance(size, bool) else None
    extra: dict[str, Any] = {}
    if all(isinstance(item.get(key), int) and not isinstance(item.get(key), bool)
           for key in ("device", "inode")):
        extra.update(device=item["device"], inode=item["inode"])
    return KeepSetItem(kind, str(item.get("path") or ""), "sandbox", "sandbox_root",
                       "keep" if keep else "remove", keep or reason, size,
                       orphan_digest(kind, item), category, extra)


def select_orphans(evidence: Mapping[str, Any], containers: Sequence[Mapping[str, Any]],
                   policy: HostCleanupPolicy, *, now: float, pins: Mapping[str, Any],
                   in_use: Iterable[str], containers_complete: bool) -> list[KeepSetItem]:
    """Admission locks, unregistered ``wp-*`` dirs, orphan follow work and expired plans.

    An incomplete collector selects nothing; directories that containers
    could hold are selected only with complete engine evidence.
    """
    busy = frozenset(in_use)
    items: list[KeepSetItem] = []
    # Reclaim large directory/plan orphans before potentially thousands of
    # zero-byte admission locks so a tight run bound frees GiB first.
    wp = evidence.get("orphan_wp_dirs") or {}
    if wp.get("complete") and containers_complete:
        for row in wp.get("items") or ():
            if row.get("path"):
                items.append(orphan_item("orphan_wp_dir", row, orphan_wp_dir_keep(
                    row, containers, policy, now=now, pins=pins, in_use=busy,
                    registry_readable=bool(wp.get("registry_readable")),
                    leases_readable=bool(wp.get("leases_readable")), leases=wp.get("leases") or ())))
    follow = evidence.get("orphan_follow_work") or {}
    if follow.get("complete") and containers_complete:
        for row in follow.get("items") or ():
            if row.get("path"):
                items.append(orphan_item("orphan_follow_work", row, orphan_follow_work_keep(
                    row, containers, policy, now=now, pins=pins, in_use=busy,
                    follows_readable=bool(follow.get("follows_readable")))))
    plans = evidence.get("resource_plans") or {}
    if plans.get("complete"):
        for row in plans.get("items") or ():
            if row.get("path"):
                items.append(orphan_item("expired_plan", row, expired_plan_keep(
                    row, policy, now=now, pins=pins, in_use=busy, uid=plans.get("owner_uid"))))
    locks = evidence.get("admission_locks") or {}
    if locks.get("complete"):
        for row in locks.get("items") or ():
            if row.get("path"):
                items.append(orphan_item("admission_lock", row, admission_lock_keep(
                    row, policy, now=now, pins=pins, in_use=busy, uid=locks.get("owner_uid"))))
    return items


@dataclass(frozen=True)
class CachePlan:
    total_bytes: int | None
    cap_bytes: int
    owner: str
    basis: str
    protected: Mapping[str, int]
    eligible_bytes: int
    planned_trim_bytes: int
    excess_bytes: int
    trim: bool
    reason: str

    def item(self) -> KeepSetItem:
        return KeepSetItem(
            "build_cache", "trim", self.owner, self.basis,
            "remove" if self.trim else "keep", self.reason,
            self.planned_trim_bytes if self.trim else self.total_bytes,
            evidence_digest(self.cap_bytes, self.owner, self.basis), "build_cache",
        )

    def to_dict(self) -> dict:
        return {
            "total_bytes": self.total_bytes, "cap_bytes": self.cap_bytes,
            "owner": self.owner, "basis": self.basis,
            "protected_bytes_by_reason": dict(self.protected),
            "eligible_bytes": self.eligible_bytes,
            "planned_trim_bytes": self.planned_trim_bytes,
            "excess_bytes": self.excess_bytes, "trim": self.trim, "reason": self.reason,
        }


def plan_build_cache(cache: Mapping[str, Any] | None, policy: HostCleanupPolicy, *,
                     pins: Mapping[str, Any]) -> CachePlan:
    """FR-007: no idle window; LRU trim of eligible cache down to the cap."""
    cap = policy.build_cache_cap_bytes
    records = [item for item in (cache or {}).get("records") or () if isinstance(item, Mapping)]
    complete = bool((cache or {}).get("complete"))
    declared_total = (cache or {}).get("total_bytes")
    total = declared_total if isinstance(declared_total, int) and not isinstance(declared_total, bool) \
        else (sum(int(item.get("size_bytes") or 0) for item in records) if complete else None)
    owner, basis = _dedicated_verdict(policy)
    protected: dict[str, int] = {}

    def protect(reason: str, amount: int) -> None:
        protected[reason] = protected.get(reason, 0) + max(int(amount), 0)

    if not complete or total is None:
        return CachePlan(total, cap, owner, basis, {}, 0, 0, 0, False, "cache_unreadable")
    cotenant = next((c.name for c in policy.cotenants if c.build_cache), None)
    blanket = ("cotenant" if cotenant else "pinned" if _pinned(pins, "build_cache")
               else None if owner == "sandbox" else "unknown_ownership")
    eligible: list[Mapping[str, Any]] = []
    if not (cache or {}).get("records_complete", True) and not records:
        # Per-record listing failed; the engine total is known. The prune
        # itself never touches cache a running build holds, so an estimate
        # of the trim is enough to act on.
        if total <= cap:
            return CachePlan(total, cap, owner, basis, {}, 0, 0, 0, False, "within_cap")
        if blanket or _pinned(pins, *(key for key in pins if key.startswith("build_cache:"))):
            reason = blanket or "pinned_records_present"
            return CachePlan(total, cap, owner, basis, {reason: total}, 0, 0, total - cap, False,
                             reason if reason != "unknown_ownership" else basis)
        return CachePlan(total, cap, owner, basis, {"records_unavailable": 0}, total - cap,
                         total - cap, 0, True, "build_cache_above_cap_estimated")
    for record in records:
        size = int(record.get("size_bytes") or 0)
        if record.get("in_use"):
            protect("in_use", size)
        elif record.get("shared"):
            # Layers an image still uses: pruning frees nothing.
            protect("shared_with_images", size)
        elif blanket:
            protect(blanket, size)
        elif _pinned(pins, str(record.get("id") or ""), "build_cache:" + str(record.get("id") or "")):
            protect("pinned", size)
        else:
            eligible.append(record)
    eligible_bytes = sum(int(item.get("size_bytes") or 0) for item in eligible)
    if total <= cap:
        return CachePlan(total, cap, owner, basis, protected, eligible_bytes, 0, 0, False,
                         "within_cap")
    planned = 0
    for record in sorted(eligible, key=lambda item: (item.get("last_used") or 0, str(item.get("id")))):
        if total - planned <= cap:
            break
        planned += int(record.get("size_bytes") or 0)
    excess = max(total - planned - cap, 0)
    if blanket and not planned:
        return CachePlan(total, cap, owner, basis, protected, eligible_bytes, 0, excess, False,
                         blanket if blanket != "unknown_ownership" else basis)
    # Individually pinned records cannot be spared by an LRU prune: fail closed.
    if protected.get("pinned") and not blanket:
        return CachePlan(total, cap, owner, basis, protected, eligible_bytes, 0, excess, False,
                         "pinned_records_present")
    if not planned:
        return CachePlan(total, cap, owner, basis, protected, eligible_bytes, 0, excess, False,
                         "no_eligible_cache")
    return CachePlan(total, cap, owner, basis, protected, eligible_bytes, planned, excess, True,
                     "build_cache_above_cap")


@dataclass(frozen=True)
class KeepSetPlan:
    items: tuple[KeepSetItem, ...]
    cache: CachePlan

    @property
    def candidates(self) -> tuple[KeepSetItem, ...]:
        return tuple(item for item in self.items if item.decision == "remove")

    @property
    def kept(self) -> tuple[KeepSetItem, ...]:
        return tuple(item for item in self.items if item.decision == "keep")


def select(evidence: Mapping[str, Any], policy: HostCleanupPolicy, *, now: float,
           pins: Mapping[str, Any], in_use_paths: Iterable[str] = (),
           present_entries: Iterable[str] = (), hosted_image_refs: Iterable[str] = (),
           hosted_config_complete: bool = True) -> KeepSetPlan:
    """Decide every host-local item (volumes, image tags, ``/tmp``, orphan hosted
    sources, admission locks, ``wp-*`` and follow work directories, expired
    plan files, build cache)."""
    docker = evidence.get("docker") or {}
    containers = list(docker.get("containers") or ())
    items: list[KeepSetItem] = []
    if docker.get("complete"):
        items += select_volumes(docker.get("volumes") or (), containers, policy, now=now,
                                pins=pins, present_entries=present_entries)
        items += select_images(docker.get("images") or (), containers, policy, now=now,
                               pins=pins, hosted_image_refs=hosted_image_refs,
                               hosted_config_complete=hosted_config_complete)
        cache = plan_build_cache(docker.get("build_cache"), policy, pins=pins)
    else:
        cache = CachePlan(None, policy.build_cache_cap_bytes, "unknown", "container_engine_unavailable",
                          {}, 0, 0, 0, False, "container_engine_unavailable")
    # Put high-yield single-step build-cache trim, hosted sources, and orphan
    # directories before /tmp so thousands of small /tmp entries cannot starve
    # multi-GiB reclamation when a run bound expires.
    items.append(cache.item())
    if docker.get("complete"):
        items += select_hosted_sources(evidence.get("hosted_sources"), evidence.get("hosted_references"),
                                       containers, policy, now=now, pins=pins, in_use=in_use_paths)
    items += select_orphans(evidence, containers, policy, now=now, pins=pins, in_use=in_use_paths,
                            containers_complete=bool(docker.get("complete")))
    tmp = evidence.get("tmp") or {}
    if tmp.get("complete"):
        items += select_tmp(tmp.get("items") or (), policy, now=now, pins=pins,
                            in_use=in_use_paths)
    return KeepSetPlan(tuple(items), cache)


# --------------------------------------------------------------------------
# reporting
# --------------------------------------------------------------------------

def kept_by_reason(items: Iterable[KeepSetItem]) -> dict[str, dict[str, int]]:
    summary: dict[str, dict[str, int]] = {}
    for item in items:
        if item.decision != "keep":
            continue
        bucket = summary.setdefault(item.reason, {"count": 0, "bytes": 0, "unmeasured": 0})
        bucket["count"] += 1
        if isinstance(item.bytes, int):
            bucket["bytes"] += item.bytes
        else:
            bucket["unmeasured"] += 1
    return dict(sorted(summary.items()))


def unknown_report(items: Iterable[KeepSetItem], *, top: int = RECORD_TOP) -> dict:
    unknown = [item for item in items if item.owner == "unknown" and item.kind != "build_cache"]
    ranked = sorted(unknown, key=lambda item: -(item.bytes or 0))
    return {
        "count": len(unknown),
        "bytes": sum(item.bytes or 0 for item in unknown),
        "by_kind": {kind: sum(1 for item in unknown if item.kind == kind)
                    for kind in sorted({item.kind for item in unknown})},
        "top": [{"identity": item.identity[:200], "bytes": item.bytes, "basis": item.basis}
                for item in ranked[:top]],
    }


def legacy_glob_report(globs: Sequence[str], candidates: Iterable[Mapping[str, Any]],
                       *, run_index: int) -> dict | None:
    """FR-013: for runs 1-7 after the change, what each former glob would have kept."""
    if not globs or run_index > LEGACY_GLOB_REPORT_RUNS:
        return None
    rows = list(candidates)
    report: dict[str, dict[str, int]] = {}
    for pattern in globs:
        matched = [row for row in rows
                   if fnmatch.fnmatchcase(str(row.get("display_name") or ""), pattern)]
        report[pattern] = {
            "count": len(matched),
            "bytes": sum(int(row.get("bytes") or 0) for row in matched),
        }
    return {"run_index": run_index, "runs_reported": LEGACY_GLOB_REPORT_RUNS, "globs": report}


def reconcile_attribution(*, used_bytes: int | None, categories: Mapping[str, int | None],
                          unknown_bytes: int, unreadable: Mapping[str, str],
                          capacity_before: Mapping[str, Any] | None = None,
                          capacity_after: Mapping[str, Any] | None = None,
                          removal_attributed_bytes: int = 0) -> dict:
    """FR-011: used = attributed + unknown + unexplained; net change kept apart.

    ``categories`` are owned or co-tenant bytes per category with unknown-
    ownership bytes already subtracted, and Docker image layers counted once
    (the engine's own image total). ``None`` marks a category that could not
    be measured; its reason goes in ``unreadable``.
    """
    attributed = {key: value for key, value in categories.items() if isinstance(value, int)}
    total_attributed = sum(attributed.values())
    unexplained = None
    overcounted = False
    if isinstance(used_bytes, int):
        unexplained = used_bytes - total_attributed - int(unknown_bytes)
        if unexplained < 0:
            overcounted = True
            unexplained = 0

    def used(capacity) -> int | None:
        value = (capacity or {}).get("used_bytes") if isinstance(capacity, Mapping) else None
        return value if isinstance(value, int) and not isinstance(value, bool) else None

    before, after = used(capacity_before), used(capacity_after)
    return {
        "used_bytes": used_bytes,
        "attributed_bytes": total_attributed,
        "attributed": dict(sorted(attributed.items())),
        "unknown_ownership_bytes": int(unknown_bytes),
        "unexplained_bytes": unexplained,
        "unexplained_ratio": (round(unexplained / used_bytes, 4)
                              if isinstance(unexplained, int) and used_bytes else None),
        "overcounted": overcounted,
        "unreadable": dict(sorted(unreadable.items())),
        "net_change_bytes": (after - before) if before is not None and after is not None else None,
        "removal_attributed_bytes": int(removal_attributed_bytes),
    }


__all__ = [
    "package_volume_evidence", "package_volume_idle_keep", "package_volume_keep",
    "CachePlan", "CoTenant", "DEFAULT_BUILD_CACHE_CAP", "DEFAULT_IDLE_WINDOW_SECONDS",
    "HostCleanupPolicy", "KeepSetContext", "KeepSetItem", "KeepSetPlan", "hosted_image_keep",
    "KeepSetPolicyError", "LEGACY_GLOB_REPORT_RUNS", "evidence_digest",
    "image_ownership", "is_anonymous_volume", "kept_by_reason", "legacy_glob_report",
    "parse_policy", "parse_size", "plan_build_cache", "reconcile_attribution",
    "sandbox_project", "select", "select_images", "select_tmp", "select_volumes",
    "tmp_ownership", "unknown_report", "volume_ownership",
    "ORPHAN_KINDS", "admission_lock_keep", "expired_plan_keep", "orphan_digest", "orphan_item",
    "orphan_follow_work_keep", "orphan_wp_dir_keep", "select_orphans",
]
