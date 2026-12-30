from __future__ import annotations
import argparse
import copy
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
import types as _types
from contextlib import contextmanager
import io
import threading
from contextlib import redirect_stdout, redirect_stderr


def _compose_ps_rows(stdout):
    # Loaded on use: the services package brings in the HTTP client.
    from sandbox.services.compose_ps import compose_ps_rows
    return compose_ps_rows(stdout)


def _json_safe_php_extensions(value):
    """Detach a normalized extension model at the state-file boundary.

    ``PhpExtensionsConfig`` intentionally exposes immutable mapping proxies and
    typed requirement objects.  The instance state is YAML/JSON persisted and
    must contain only ordinary scalar/list/dict values.  Keep this helper
    local to the instance boundary so the config model remains immutable and
    the omitted-field path does not gain a synthetic key.
    """
    if hasattr(value, "to_dict") and callable(value.to_dict):
        value = value.to_dict()
    elif hasattr(value, "as_dict") and callable(value.as_dict):
        value = value.as_dict()
    if isinstance(value, Mapping):
        return {str(key): _json_safe_php_extensions(item)
                for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_json_safe_php_extensions(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    raise TypeError("phpExtensions contains a non-serializable value")


def resolve_instances(cfg: dict) -> dict[str, dict]:
    """Return {instance_name: resolved_instance_config}.

    Each resolved dict has: wordpress_port, db_port, mailpit_port,
    admin (dict), wordpress_image, mariadb_image, wpcli_image,
    project (str|None). Values come from per-instance overrides
    first, then the top-level runtime: block, then hardcoded defaults.
    """
    runtime = cfg.get("runtime", {}) or {}
    instances = cfg.get("instances")

    def merged(inst: dict) -> dict:
        # Per-instance values override runtime defaults; admin dict is
        # shallow-merged so a per-instance override (e.g. site_title)
        # doesn't require restating user/password/email.
        rt_admin = (runtime.get("admin") or {})
        inst_admin = (inst.get("admin") or {})
        # Version pins (per-project knobs). The web image is resolved
        # server-aware at render time from these; the wpcli image follows the
        # PHP pin so test runs (composer/phpunit in wpcli) match. Coerce to str
        # — PyYAML parses an unquoted `php_version: 8.1` as a float and `8` as
        # an int, which would crash the litespeed `.replace('.', '')` and yield
        # malformed tags on apache/nginx.
        def _ver(v):
            return str(v) if v not in (None, "") else None
        php_version = _ver(inst.get("php_version", runtime.get("php_version")))
        wp_version = _ver(inst.get("wp_version", runtime.get("wp_version")))
        # The bare "wordpress:cli" is the default sentinel → derive from the PHP
        # pin so tests (composer + phpunit run in the wpcli container) execute
        # under the project's PHP. A non-default explicit image always wins.
        wpcli_explicit = inst.get("wpcli_image", runtime.get("wpcli_image"))
        wpcli_image = (wpcli_explicit
                       if wpcli_explicit and wpcli_explicit != "wordpress:cli"
                       else _cli_image(php_version))
        resolved = {
            "wordpress_port": inst.get("wordpress_port",
                                       runtime.get("wordpress_port", 8088)),
            "db_port": inst.get("db_port",
                                runtime.get("db_port", 3307)),
            "mailpit_port": inst.get("mailpit_port",
                                     runtime.get("mailpit_port", 8025)),
            "wordpress_image": inst.get("wordpress_image",
                                        runtime.get("wordpress_image",
                                                    "wordpress:latest")),
            "mariadb_image": inst.get("mariadb_image",
                                      runtime.get("mariadb_image",
                                                  "mariadb:latest")),
            "wpcli_image": wpcli_image,
            "php_version": php_version,
            "wp_version": wp_version,
            "admin": {**rt_admin, **inst_admin},
            "project": inst.get("project"),
            # Web server stack: apache (default) | nginx | litespeed.
            # Only the compose web tier differs per server (see
            # render_compose); db/mailpit are server-agnostic.
            "server": _valid_server(inst.get("server",
                                             runtime.get("server", "nginx"))),
            # Optional custom local domain (e.g. xspeed.tst) mapped to
            # 127.0.0.1 via /etc/hosts. None → plain localhost:<port>.
            "domain": inst.get("domain"),
            # Extra bind-mount sources for plugin repos / mappings outside
            # plugins_home. Written by ensure_instance; injected into compose.
            "extra_mounts": inst.get("extra_mounts",
                                     runtime.get("extra_mounts", [])) or [],
            # Project wp-config constants (sandbox.config.json `config`) and
            # multisite flag (False | True | "subdirectory" | "subdomain").
            # Written by ensure_instance; rendered into WORDPRESS_CONFIG_EXTRA
            # and acted on at install time (multisite-convert).
            "wp_config": inst.get("wp_config",
                                  runtime.get("wp_config", {})) or {},
            "multisite": inst.get("multisite",
                                  runtime.get("multisite", False)),
        }
        # ``phpExtensions`` is an additive WordPress-only capability.  Keep
        # the legacy resolved shape byte-compatible when it is omitted; when
        # present, carry only the detached JSON/YAML-safe mapping persisted by
        # ``_build_instance_block`` (never the immutable config model itself).
        extension_requirements = inst.get(
            "php_extensions", runtime.get("php_extensions"))
        if extension_requirements is None:
            extension_requirements = inst.get(
                "phpExtensions", runtime.get("phpExtensions"))
        if extension_requirements is not None:
            resolved["php_extensions"] = _json_safe_php_extensions(
                extension_requirements)
        lifecycle = inst.get("instance_lifecycle", runtime.get("instance_lifecycle"))
        if lifecycle is not None:
            from sandbox.config.instance_lifecycle import normalize_instance_lifecycle
            resolved["instance_lifecycle"] = normalize_instance_lifecycle(lifecycle)
        # Activation credentials are generated once when an opted-in instance
        # is materialized and then retained in the machine-local instance
        # block.  Carry the opaque route metadata through the internal
        # resolution boundary so the activation catalog can validate and
        # authorize it; public inventory serializers must continue to omit it.
        activation_route = inst.get("activation_route", runtime.get("activation_route"))
        if isinstance(activation_route, Mapping):
            resolved["activation_route"] = {
                str(key): _json_safe_php_extensions(value)
                for key, value in activation_route.items()
            }
        # Trusted, adapter-produced extension plan inputs are optional state;
        # preserve them only when present so the omission path remains exactly
        # the historical resolved mapping.
        for extension_key in (
                "php_extension_parent_digest", "php_extension_parent_digests",
                "php_extension_parent_images", "php_extension_digest", "wpcli_image_digest", "platform",
                "architecture"):
            value = inst.get(extension_key, runtime.get(extension_key))
            if value is not None:
                resolved[extension_key] = _json_safe_php_extensions(value)
        # Network exposure is opt-in. Only an explicit true is carried, so the
        # default resolved mapping keeps its historical shape and the compose
        # renderer publishes on loopback (see `publish_hosts`).
        if inst.get("expose_to_network") is True:
            resolved["expose_to_network"] = True
        if inst.get("object_cache"):
            from sandbox.config.object_cache import OBJECT_CACHE_SERVICES
            resolved["object_cache"] = [
                name for name in OBJECT_CACHE_SERVICES if name in inst.get("object_cache")
            ]
        if inst.get("instance_incarnation_id") is not None:
            resolved["instance_incarnation_id"] = inst.get("instance_incarnation_id")
        if inst.get("server_config_mount_id") is not None:
            resolved["server_config_mount_id"] = inst.get("server_config_mount_id")
        return resolved

    # Per-project model: the authoritative instance list is the on-disk registry
    # (project root -> instance). Per-instance config is pulled from the merged
    # `instances:` block (sandbox.local.yml, written by ensure_instance); a stale
    # block with no registry entry (e.g. a legacy `main`) is ignored. There is no
    # synthesized/implicit instance.
    # The registry entry caches each instance's ports/server/domain; overlay the
    # sandbox.local.yml block on top so an instance whose block was lost still
    # resolves to its REAL ports (not the shared hardcoded defaults → collision).
    _RKEYS = ("wordpress_port", "db_port", "mailpit_port", "server", "domain", "instance_incarnation_id", "server_config_mount_id")
    try:
        reg = {e["instance"]: e for e in _core().registry_all().values()
               if e.get("instance") and e.get("kind") != "compose"}
    except Exception:
        reg = {}
    reg_names = set(reg) | set(instances or {})

    def _cfg_for(name):
        entry = reg.get(name) or {}
        base = {k: entry[k] for k in _RKEYS if entry.get(k) is not None}
        base.update((instances or {}).get(name) or {})  # local.yml block wins
        return base

    return {name: merged(_cfg_for(name)) for name in sorted(reg_names)}


def wp_dir(instance: str) -> Path:
    """Per-instance WordPress install dir."""
    return RUNTIME_DIR / f"wp-{instance}"


def plugins_dir(instance: str) -> Path:
    return wp_dir(instance) / "wp-content" / "plugins"


def focus_file(instance: str) -> Path:
    return ROOT / f".focus.{instance}"


def snapshots_dir(instance: str) -> Path:
    return RUNTIME_DIR / "snapshots" / instance


def project_name(instance: str) -> str:
    """docker-compose project name — must be unique per instance."""
    return f"sandbox-{instance}"


def _next_free_port(start: int, used: set[int]) -> int:
    """Find the next port >= start that is not in `used` and not bound by
    another local listener. Avoids handing out a port the OS will reject."""
    import socket
    p = start
    while True:
        if p not in used:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                try:
                    s.bind(("127.0.0.1", p))
                    return p
                except OSError:
                    pass
        p += 1


def _ensure_distinct_ports(ports: dict[str, int], used_by_others: set[int]) -> dict[str, int]:
    """Ensure wordpress_port, db_port, and mailpit_port are mutually distinct
    and do not collide with ports used by other instances."""
    res = dict(ports)
    claimed = set(used_by_others)
    wp = res.get("wordpress_port", 8188)
    if wp in claimed:
        wp = _next_free_port(wp, claimed)
    res["wordpress_port"] = wp
    claimed.add(wp)

    db = res.get("db_port", 3318)
    if db in claimed:
        db = _next_free_port(db, claimed)
    res["db_port"] = db
    claimed.add(db)

    mp = res.get("mailpit_port", 8125)
    if mp in claimed:
        mp = _next_free_port(mp, claimed)
    res["mailpit_port"] = mp
    claimed.add(mp)
    return res


def _pick_instance_ports(cfg: dict, *, preferred_port: int | None = None) -> dict[str, int]:
    """Pick wordpress_port, db_port, mailpit_port for a new instance.

    Walks every defined instance's resolved config to collect ports
    already claimed, then bumps each base by 1 until we find a free trio.
    Bases are picked off `main`'s defaults so new instances stay in the
    same numeric neighborhood (8188 → 8189 → 8190 …).
    """
    instances = resolve_instances(cfg)
    used: set[int] = set()
    for inst in instances.values():
        used.update({inst["wordpress_port"], inst["db_port"], inst["mailpit_port"]})
    # Base ports for the instance neighborhood (8188, 8189, …); overridable via
    # the top-level runtime: block. The base itself is assignable now that there
    # is no `main` instance occupying it (start AT the base, not base+1).
    runtime = cfg.get("runtime", {}) or {}
    base_wp = preferred_port if preferred_port is not None else runtime.get("wordpress_port", 8188)
    base_db = runtime.get("db_port", 3318)
    base_mp = runtime.get("mailpit_port", 8125)
    ports = {}
    for key, base in (("wordpress_port", base_wp), ("db_port", base_db),
                      ("mailpit_port", base_mp)):
        ports[key] = _next_free_port(base, used)
        used.add(ports[key])
    return ports


def _port_busy_by_other(port: int, own_project: str) -> bool:
    """True if `port` is bound by something OTHER than this instance's own
    compose project. A port published by our own (already-running) container is
    NOT a conflict — re-running setup on a healthy install must not churn ports.
    """
    import socket
    # Free to bind → not busy at all.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind(("127.0.0.1", port)); return False
        except OSError:
            pass
    # Busy — is it OUR container holding it? Check docker for a published port
    # owned by own_project. If yes, not a conflict.
    res = subprocess.run(
        ["docker", "ps", "--filter", f"publish={port}",
         "--format", "{{.Names}}"], capture_output=True, text=True)
    names = (res.stdout or "")
    return own_project not in names


def _resolve_port_conflicts(cfg: dict, *, instance_names: set[str] | None = None) -> dict:
    """Before booting, ensure each instance's ports are free (or already ours).
    If a port collides with another listener, bump the whole instance to a free
    trio and persist to sandbox.local.yml. Returns the (possibly reloaded) cfg.
    """
    instances = resolve_instances(cfg)
    used: set[int] = set()
    for ic in instances.values():
        used.update({ic["wordpress_port"], ic["db_port"], ic["mailpit_port"]})
    changed = False
    local = _local_yaml()
    for name, ic in instances.items():
        if instance_names is not None and name not in instance_names:
            continue
        proj = project_name(name)
        wp, db, mp = ic["wordpress_port"], ic["db_port"], ic["mailpit_port"]
        conflict = (len({wp, db, mp}) != 3
                    or _port_busy_by_other(wp, proj)
                    or _port_busy_by_other(db, proj)
                    or _port_busy_by_other(mp, proj))
        if not conflict:
            continue
        # Pick a fresh free trio (avoid all currently-claimed ports).
        # A duplicate can also belong to another registered instance. Rebuild
        # reservations without only this owner instead of discarding a shared
        # value from the global set.
        used = {other[key] for other_name, other in instances.items()
                if other_name != name
                for key in ("wordpress_port", "db_port", "mailpit_port")}
        new_wp = _next_free_port(max(wp, 8188), used); used.add(new_wp)
        new_db = _next_free_port(max(db, 3318), used); used.add(new_db)
        new_mp = _next_free_port(max(mp, 8125), used); used.add(new_mp)
        info(f"port conflict for '{name}' (WP {wp}/DB {db}/mail {mp} busy) → "
             f"using WP {new_wp}/DB {new_db}/mail {new_mp}")
        blk = local.setdefault("instances", {}).setdefault(name, {})
        blk["wordpress_port"], blk["db_port"], blk["mailpit_port"] = \
            new_wp, new_db, new_mp
        instances[name] = dict(ic, wordpress_port=new_wp,
                               db_port=new_db, mailpit_port=new_mp)
        try:
            sc = _core()
            owner = sc.registry_find_instance(name)
            if owner and owner.get("root"):
                sc.registry_put(owner["root"], label=owner.get("label"),
                                wordpress_port=new_wp, db_port=new_db, mailpit_port=new_mp)
        except Exception:
            pass
        changed = True
    if changed:
        _write_local_yaml(local)
        cfg = load_config()
        write_compose_files(cfg)
        ok("adjusted ports to avoid conflicts (saved to sandbox.local.yml)")
    return cfg


def _core():
    """Lazy import of the shared sandbox_core module (CLI + MCP share it).
    ROOT is the resolved sandbox dir, so this works even via the global symlink."""
    import sys
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    import sandbox_core
    return sandbox_core


def _cwd_instance(label: str | None = None) -> str | None:
    """Resolve the instance owning the current working directory's project via
    the on-disk registry. label=None resolves the sole/default instance for
    that root (back-compat); a specific label resolves that exact instance.
    Returns the instance name, or None when cwd isn't a registered project, OR
    when the root has multiple instances and no label/default disambiguates it
    — the caller then errors with the ambiguity (there is no fallback instance).

    This is what lets `sb <cmd>` (no --instance) target the project you're
    standing in — mirroring how the MCP tools route by project_dir."""
    sc = _core()
    try:
        root = sc.find_project_root(Path.cwd())
    except Exception:
        return None
    entry = resolve_registered_instance(str(root), label=label)
    return entry.get("instance") if entry else None


def resolve_registered_instance(project_dir: str | Path, label: str | None = None) -> dict | None:
    """Resolve one registry record from a project directory, with guidance.

    This is the kind-neutral lookup seam used by CLI/MCP composition roots.  It
    canonicalizes a nested caller path through the same project-root finder as
    configuration, then selects an exact label.  A root with more than one
    record is never guessed when no default identity is available; the error
    names every label and gives the concrete ``--label``/``label=`` remedy.
    """
    sc = _core()
    try:
        root = sc.find_project_root(project_dir)
    except Exception:
        root = Path(project_dir).expanduser().resolve()
    records = list(sc.registry_list_for_root(str(root)))
    if label is not None:
        return next((record for record in records if record.get("label") == label), None)
    if not records:
        return None
    if len(records) == 1:
        return records[0]
    default = next((record for record in records if record.get("is_default")), None)
    if default is not None:
        return default
    labels = ", ".join(str(record.get("label")) for record in records)
    raise sc.ConfigError(
        f"project {root} has multiple registered instances ({labels}); "
        "pass an exact --label (or label=) to select one"
    )


def _server_config_registry_identity_fields(
        existing: Mapping | None, *, random_bytes=None) -> dict:
    """Mint only for a truly new record; preserve existing and legacy records."""
    from sandbox.server_config.models import InstanceIdentityProjection

    if existing is None:
        kwargs = {} if random_bytes is None else {"random_bytes": random_bytes}
        projection = InstanceIdentityProjection.for_new_instance(**kwargs)
        return {
            "instance_incarnation_id": projection.instance_incarnation_id,
            "server_config_mount_id": projection.server_config_mount_id,
        }
    projection = InstanceIdentityProjection.from_existing_record(existing)
    if projection.is_legacy:
        return {}
    return {
        "instance_incarnation_id": projection.instance_incarnation_id,
        "server_config_mount_id": projection.server_config_mount_id,
    }


def _server_config_attached_identity_fields(
        existing: Mapping | None, server: str | None = None) -> dict:
    """Attach projected server-config mount to an existing modern instance."""
    from sandbox.server_config.models import InstanceIdentityProjection
    from sandbox.server_config.context import project_mount
    from sandbox.core._paths import RUNTIME_DIR

    projection = InstanceIdentityProjection.from_existing_record(existing or {})
    if projection.is_legacy or server not in ("nginx", "litespeed"):
        return _server_config_registry_identity_fields(existing)
    mount = project_mount(RUNTIME_DIR / "server-config", projection.instance_incarnation_id)
    attached = projection.stage_mount(mount.mount_id)
    return {
        "instance_incarnation_id": attached.instance_incarnation_id,
        "server_config_mount_id": attached.server_config_mount_id,
    }


def _server_config_identity_snapshot(existing: Mapping | None) -> dict:
    """Capture exact opaque fields, including the unattached legacy state."""
    from sandbox.server_config.models import InstanceIdentityProjection

    projection = InstanceIdentityProjection.from_existing_record(existing or {})
    return {
        "instance_incarnation_id": projection.instance_incarnation_id,
        "server_config_mount_id": projection.server_config_mount_id,
    }


def _git_branch(root: str) -> str | None:
    """Current branch of `root`, or None when it isn't a git checkout, HEAD is
    detached, or git isn't installed. Used only to flavour derived names, so
    every failure mode degrades to the plain basename."""
    # symbolic-ref, not `rev-parse --abbrev-ref`: it resolves the branch on a
    # fresh checkout with no commits yet (rev-parse fails there, and a just-
    # cloned/inited project is exactly when the first instance is minted), and
    # it exits non-zero on detached HEAD instead of printing literal "HEAD".
    try:
        res = subprocess.run(
            ["git", "-C", str(root), "symbolic-ref", "--quiet", "--short", "HEAD"],
            capture_output=True, text=True, timeout=5)
    except Exception:
        return None
    if res.returncode != 0:
        return None
    return (res.stdout or "").strip() or None


def _git_repo_basename(root: str) -> str | None:
    """Canonical repository basename, including from a linked worktree.

    Generated worktree directories (for example ``t3code-360e3021``) are
    transport details, not project identity. The common Git directory remains
    under the primary checkout, so its parent supplies the stable repo name.
    """
    try:
        res = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--path-format=absolute",
             "--git-common-dir"],
            capture_output=True, text=True, timeout=5)
    except Exception:
        return None
    if res.returncode != 0:
        return None
    common = Path((res.stdout or "").strip())
    if not common.name:
        return None
    return common.parent.name if common.name == ".git" else common.name


def _meaningful_branch(root: str, branch: str | None) -> str | None:
    """Drop a generated-worktree namespace from its matching branch name."""
    if not branch:
        return None
    worktree = Path(root).name.lower()
    match = re.fullmatch(r"([a-z0-9]+)-[0-9a-f]{6,}", worktree)
    if match and branch.lower().startswith(f"{match.group(1)}/"):
        return branch.split("/", 1)[1]
    return branch


def _fit_stem(base: str, branch: str, budget: int) -> str:
    """`<basename>-<branch>` squeezed into `budget` chars without letting either
    half disappear. The branch is capped at half the budget so a long branch
    can't swallow the repo identity, and the basename side is re-truncated to
    whatever remains (dash-stripped, so a cut landing on a hyphen doesn't leave
    a double dash)."""
    if not branch or branch == base:
        return base[:budget]
    branch = branch[:max(budget // 2, 1)].strip("-")
    keep = max(budget - len(branch) - 1, 3)
    return f"{base[:keep].strip('-')}-{branch}"[:budget]


def _derive_instance_name(root: str, taken: set, label: str = "default") -> str:
    """A valid, unique instance name from a project dir basename plus its git
    branch (`<basename>-<branch>`), so two worktrees/branches of one repo read
    apart at a glance. Non-git roots, detached HEAD, or a branch equal to the
    basename fall back to the plain basename. The default label reuses that
    stem. A non-default label is APPENDED AFTER truncating the stem (reserving
    room for the `-<label>` suffix), not folded in before truncation —
    otherwise a basename that already fills the 24-char budget (common with
    long plugin-repo names) eats the whole suffix, two labels of the same root
    collide on the same truncated name, and the label silently disappears into
    an anonymous `-2` (multi-instance-per-root).

    Existing instances keep their recorded name: ensure_instance reuses the
    registry record for a (root, label) and only calls this for a brand-new
    one, so switching branches in place never renames a live stack."""
    norm = lambda s: re.sub(r"[^a-z0-9]+", "-", (s or "").lower()).strip("-")
    base_norm = norm(_git_repo_basename(root) or Path(root).name) or "proj"
    branch_norm = norm(_meaningful_branch(root, _git_branch(root)))
    if label == "default":
        seed = _fit_stem(base_norm, branch_norm, 24)
    else:
        suffix = f"-{norm(label)}"
        seed = _fit_stem(base_norm, branch_norm, max(24 - len(suffix), 1)) + suffix
    # Truncate to 24 first, THEN strip dashes, so a cut that lands on a hyphen
    # (e.g. "templately-nav-menu-url-replace"[:24] → "templately-nav-menu-url-")
    # doesn't leave an invalid trailing hyphen in the instance name / domain.
    base = seed[:24].strip("-") or "proj"
    if not re.match(r"^[a-z0-9]", base):
        base = "p-" + base
    name, i = base, 2
    while name in taken:
        name, i = f"{base}-{i}", i + 1
    return name


def _warn_version_drift(cfg: dict, instance_name, pconf: dict) -> None:
    """Warn when a project's config version pins no longer match the running
    instance's image. ensure_instance returns the live instance unchanged, so
    without this the skew is silent (tests can run against a different WP/PHP
    than the live site)."""
    if not instance_name:
        return
    inst = resolve_instances(cfg).get(instance_name, {})
    norm = lambda v: str(v) if v not in (None, "") else None
    cur = (norm(inst.get("php_version")), norm(inst.get("wp_version")))
    want = (norm(pconf.get("phpVersion")), norm(pconf.get("wpVersion")))
    if cur == want:
        return
    root = pconf.get("root") or "."
    info(f"⚠ '{instance_name}' is running php={cur[0] or 'latest'}/wp={cur[1] or 'latest'} "
         f"but config now pins php={want[0] or 'latest'}/wp={want[1] or 'latest'}. "
         f"Reconcile in place: ./sb apply --project-dir {root} "
         f"(php = web tier recreate, wp = core update, no data loss).")


def _live_wp_core_version(instance: str) -> str | None:
    """The WordPress version the instance is ACTUALLY running, or None when no
    core is installed yet / wp-cli can't answer."""
    res = wpcli(["core", "version"], instance=instance,
                check=False, capture=True)
    if getattr(res, "returncode", 1) not in (0, None):
        return None
    lines = [ln.strip() for ln in (getattr(res, "stdout", "") or "").splitlines()
             if ln.strip()]
    if not lines:
        return None
    v = lines[-1]
    return v if re.match(r"^\d+(\.\d+)*(-\S+)?$", v) else None


def _reconcile_wp_core(instance: str, inst_cfg: dict, pconf: dict) -> dict:
    """Bring the RUNNING WordPress core in line with the project config.

    The image is PHP-only and core is downloaded into the bind mount at install
    time (see cmd_install), so nothing about a container recreate re-versions
    WordPress — an instance keeps whatever core it was installed with forever.
    That is how an instance sits on an old patch release long after its config
    changed: a pin edit only affected NEW instances, and dropping a pin affected
    nothing at all. Apply owns that reconcile:

      * pinned `wpVersion` and live core differs → `wp core update --version=<pin>
        --force` (works in both directions, so a downgrade for a version-specific
        repro works too);
      * no pin → preserve the live core.  Unpinned means "latest" for a new
        install, but an in-place lifecycle apply must not silently upgrade a
        working site; use an explicit `wpVersion` (or recreate) to move it.

    Then `wp core update-db` (network-wide on multisite), because a core swap
    under a live DB leaves the schema at the old version otherwise.

    Non-fatal by construction: a wp.org hiccup or an update failure warns and
    leaves the site on its current core rather than failing the whole apply.
    """
    want = pconf.get("wpVersion")
    want = str(want) if want not in (None, "") else None
    live = _live_wp_core_version(instance)
    if live is None:
        info("apply: no WordPress core to reconcile yet (skipping core update)")
        return {"changed": False, "reason": "not-installed"}
    if not want:
        return {"changed": False, "from": live, "to": live,
                "reason": "unpinned-preserved"}
    if want and live == want:
        return {"changed": False, "from": live, "to": live}
    if want:
        info(f"apply: WordPress core {live} → {want} (pinned)…")
        args = ["core", "update", f"--version={want}", "--force"]
    else:
        args = ["core", "update"]
    res = wpcli(args, instance=instance, check=False, capture=True)
    if getattr(res, "returncode", 1) not in (0, None):
        detail = ((getattr(res, "stderr", "") or getattr(res, "stdout", "")
                   or "").strip().splitlines() or [""])[-1]
        info(f"⚠ WordPress core reconcile failed ({detail[:200]}); "
             f"site stays on {live}")
        return {"changed": False, "from": live, "to": live,
                "error": detail[:200]}
    now = _live_wp_core_version(instance) or want or live
    if now == live:
        return {"changed": False, "from": live, "to": now}
    network = ["--network"] if _multisite_mode(inst_cfg) else []
    wpcli(["core", "update-db", *network], instance=instance,
          check=False, capture=True)
    ok(f"WordPress core {live} → {now}")
    return {"changed": True, "from": live, "to": now}


def _is_mailpit_response(headers, body: bytes = b"") -> bool:
    """True if response headers or body match Mailpit's signature."""
    try:
        if headers:
            server = str(headers.get("Server") or "").lower()
            if "mailpit" in server:
                return True
            if "mailpit" in str(headers.get("X-Server") or "").lower():
                return True
        if body and isinstance(body, (bytes, bytearray)):
            body_lower = body.lower()
            if b"<title>mailpit" in body_lower or b"axllent/mailpit" in body_lower:
                return True
    except Exception:
        pass
    return False


def _wait_http(port: int, timeout: int = 30) -> bool:
    # WordPress can already redirect to its configured clean URL. Following
    # that redirect mixes backend liveness with DNS/TLS and can reject a working
    # backend before the owned route has been repaired. Final route acceptance
    # is a separate gate after installation and URL reconciliation.
    return _wait_reachable({"wordpress_port": port}, timeout=timeout, backend_only=True)


def _wait_reachable(inst_cfg: dict, timeout: int = 30, *, backend_only: bool = False,
                    require_application_success: bool = False,
                    canonical_url: str | None = None) -> bool:
    """Wait for the instance's canonical URL without following redirects.

    ``site_url`` selects the real browser URL (including a secured proxy host)
    rather than merely checking the published port.  A response in the
    2xx--4xx range proves that the web tier answered; 5xx responses and
    transport failures keep retrying until the bounded timeout expires.  The
    redirect handler is deliberately disabled so a redirect to a stale or
    unrelated host cannot make the health gate report the wrong service as
    reachable.  Local mkcert certificates are not necessarily in Python's
    trust store, so HTTPS verification is disabled for this loopback probe.
    """
    import ssl
    import time
    import urllib.error
    import urllib.request
    from urllib.parse import urljoin, urlsplit

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    if backend_only:
        # A forward-auth wake must not probe through its own pending gate.
        # Check the owned backend directly and never follow its redirects.
        port = inst_cfg.get("http_port", inst_cfg.get("wordpress_port"))
        if type(port) is not int or not 1 <= port <= 65535:
            return False
        url = f"http://localhost:{port}"
    else:
        url = canonical_url if canonical_url is not None else site_url(inst_cfg)

    def acceptable(status, headers) -> bool:
        if not require_application_success:
            return 200 <= status < 500
        if 200 <= status < 300:
            return True
        if 300 <= status < 400:
            location = headers.get("Location") if headers is not None else None
            if not location:
                return False
            try:
                original = urlsplit(url)
                destination = urlsplit(urljoin(url, location))
            except ValueError:
                return False
            if (destination.scheme, destination.netloc) == (original.scheme, original.netloc):
                return True
            orig_host = original.hostname or ""
            dest_host = destination.hostname or ""
            if orig_host in ("localhost", "127.0.0.1"):
                inst_domain = inst_cfg.get("domain") or ""
                if dest_host in ("localhost", "127.0.0.1") or (inst_domain and dest_host == inst_domain):
                    return True
            return False
        return False

    ctx = ssl._create_unverified_context()
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        _NoRedirect,
        urllib.request.HTTPSHandler(context=ctx),
    )
    for attempt in range(timeout):
        try:
            response = opener.open(url, timeout=2)
            try:
                status = getattr(response, "status", None)
                if status is None:
                    status = response.getcode()
                headers = getattr(response, "headers", None)
                body = response.read(1024) if hasattr(response, "read") else b""
                if not _is_mailpit_response(headers, body) and acceptable(status, headers):
                    return True
            finally:
                close = getattr(response, "close", None)
                if close is not None:
                    close()
        except urllib.error.HTTPError as e:
            status = e.code
            headers = e.headers
            body = e.read(1024) if hasattr(e, "read") else b""
            accepted = not _is_mailpit_response(headers, body) and acceptable(status, headers)
            close = getattr(e, "close", None)
            if close is not None:
                close()
            if accepted:
                return True
        except Exception:
            pass
        if attempt + 1 < timeout:
            time.sleep(1)
    return False


def _instance_reachable(entry: dict) -> bool:
    """Probe the instance's canonical URL — localhost:<port> for a plain docker
    instance, or its https://<name>.<tld> proxy URL when secured. A secured
    MULTISITE 500s on localhost (its DOMAIN_CURRENT_SITE is the .tld host), so we
    must probe the real URL, not the port. The mkcert CA may be OS-trusted but
    isn't in Python's bundle, so skip cert verification; we only ask 'does WP
    resolve a site here'. A 4xx (e.g. a login redirect) still counts as up."""
    import ssl
    import urllib.error
    import urllib.request
    url = entry.get("url")
    if not url:
        port = entry.get("wordpress_port")
        if not port:
            return False
        url = f"http://localhost:{port}"
    try:
        resp = urllib.request.urlopen(
            url, timeout=3, context=ssl._create_unverified_context())
        body = resp.read(1024) if hasattr(resp, "read") else b""
        if _is_mailpit_response(resp.headers, body):
            return False
        return True
    except urllib.error.HTTPError as e:
        body = e.read(1024) if hasattr(e, "read") else b""
        if _is_mailpit_response(e.headers, body):
            return False
        return e.code < 500
    except Exception:
        return False


_WP_INSTALL_STATE_INSTALLED = "installed"
_WP_INSTALL_STATE_UNINSTALLED = "uninstalled"
_WP_INSTALL_STATE_UNAVAILABLE = "unavailable"
_WP_INSTALL_STATE_TIMEOUT = 15


def _clean_wp_diagnostic_output(text: str) -> str:
    """Strip known PHP runtime noise, compose lifecycle logs, and uninstalled notices."""
    cleaned_lines = []
    for line in text.splitlines():
        trimmed = line.strip()
        if not trimmed:
            continue
        # PHP notices, warnings, deprecations
        if trimmed.startswith((
            "Warning:", "Notice:", "Deprecated:",
            "PHP Warning:", "PHP Notice:", "PHP Deprecated:",
        )):
            continue
        # Compose lifecycle output when running via one-shot wpcli
        if trimmed.startswith((
            "Container ", "Network ", "Volume ",
            "Creating ", "Created ", "Starting ", "Started ",
        )):
            continue
        # WP-CLI uninstalled site indications
        lowered = trimmed.lower()
        if any(marker in lowered for marker in (
            "not installed",
            "this does not seem to be a wordpress installation",
            "wp core install",
            "the used path is:",
            "pass --path=",
            "tables not found",
            "doesn't exist",
            "error: wordpress",
        )):
            continue
        cleaned_lines.append(trimmed)
    return "\n".join(cleaned_lines)


WORDPRESS_LATEST_DOWNLOAD_URL = "https://wordpress.org/latest.tar.gz"
# --quiet: for a URL download over the image's own core WP-CLI always warns
# "Failed to find WordPress version. Please cleanup files manually.", which
# needs no action. Errors are still printed.
WORDPRESS_LATEST_DOWNLOAD_ARGS = (
    "core", "download", WORDPRESS_LATEST_DOWNLOAD_URL, "--force", "--quiet",
)


# What the MariaDB image does on a first boot, safe to repeat: nothing existing
# is replaced. The second client call covers a first boot that was stopped
# before the image set the root password.
_DECLARED_DATABASE_SCRIPT = r"""
sql="CREATE DATABASE IF NOT EXISTS \`$MARIADB_DATABASE\`;
CREATE USER IF NOT EXISTS '$MARIADB_USER'@'%' IDENTIFIED BY '$MARIADB_PASSWORD';
GRANT ALL ON \`$MARIADB_DATABASE\`.* TO '$MARIADB_USER'@'%';"
MYSQL_PWD="$MARIADB_ROOT_PASSWORD" mariadb --user=root -e "$sql" 2>/dev/null ||
mariadb --user=root --skip-password -e "$sql"
"""


def _ensure_declared_database(instance: str) -> None:
    """Finish a database first boot that was interrupted.

    The image creates the database and its user only while it initializes an
    empty volume. If Docker stops during that, every later start skips the
    step and `core install` fails with "Cannot select database".
    """
    ready = wpcli(["db", "query", "SELECT 1", "--skip-column-names"],
                  instance=instance, check=False, capture=True, timeout=30)
    if getattr(ready, "returncode", 1) == 0:
        return
    info("the declared database is not usable; creating it if it is missing…")
    repaired = compose("exec", "-T", "db", "sh", "-c", _DECLARED_DATABASE_SCRIPT,
                       instance=instance, check=False, capture=True, timeout=60)
    if getattr(repaired, "returncode", 1) == 0:
        return
    from sandbox.services.redaction import redact_text
    detail = " ".join(redact_text(str(getattr(repaired, "stderr", "") or "")).split())[-300:]
    error = _core().ConfigError(
        f"instance_database_unavailable: the database of '{instance}' is not usable and "
        f"could not be created{': ' + detail if detail else ''}. Inspect it with "
        f"`sb logs --instance {instance}` and fix the cause it shows, then rerun "
        "`sb ensure`: it continues this setup. Existing data was not changed.")
    error.code = "instance_database_unavailable"
    raise error


def _drop_stale_multisite_marker(instance: str) -> None:
    """Remove a multisite marker whose network tables do not exist.

    The marker turns on DOMAIN_CURRENT_SITE. Left behind by an earlier
    instance or an interrupted conversion, it makes every WP-CLI call fail
    with "Site not found" before `core install` can run.
    """
    marker = wp_dir(instance) / MULTISITE_MARKER
    if not marker.exists():
        return
    tables = wpcli(["db", "query", r"SHOW TABLES LIKE '%\_blogs'", "--skip-column-names"],
                   instance=instance, check=False, capture=True, timeout=30)
    if getattr(tables, "returncode", 1) != 0 or (getattr(tables, "stdout", "") or "").strip():
        return
    info("removing a multisite marker left without network tables…")
    try:
        marker.unlink(missing_ok=True)
    except PermissionError:
        docroot = _server_runtime(resolve_instances(load_config())[instance]
                                  .get("server", "nginx"))["docroot"]
        compose("exec", "-T", "wp", "rm", "-f", f"{docroot}/{MULTISITE_MARKER}",
                instance=instance, check=False, capture=True, timeout=30)


def _wp_core_install_state(instance: str, *, timeout: float = _WP_INSTALL_STATE_TIMEOUT) -> str:
    """Classify a bounded, read-only WordPress install-state observation.

    A ready HTTP setup screen can be served before WordPress has initialized
    its database.  ``wp core is-installed`` is the authoritative first probe.
    Its only resume-safe negative result is an empty or clean diagnostic ``rc=1``
    response followed by a successful, bounded ``SELECT 1`` database probe.
    Transport failures, malformed results, timeouts, or unexpected errors make
    the state unavailable so callers can fail closed before a write-capable ensure step.
    """
    try:
        result = wpcli(
            ["core", "is-installed"], instance=instance,
            check=False, capture=True, timeout=timeout,
        )
    except Exception:
        return _WP_INSTALL_STATE_UNAVAILABLE

    returncode = getattr(result, "returncode", None)
    stdout = getattr(result, "stdout", None)
    stderr = getattr(result, "stderr", None)
    if (isinstance(returncode, bool) or not isinstance(returncode, int) or
            not isinstance(stdout, str) or not isinstance(stderr, str)):
        return _WP_INSTALL_STATE_UNAVAILABLE
    if returncode == 0:
        return _WP_INSTALL_STATE_INSTALLED
    if returncode != 1:
        return _WP_INSTALL_STATE_UNAVAILABLE

    clean_stdout = _clean_wp_diagnostic_output(stdout)
    clean_stderr = _clean_wp_diagnostic_output(stderr)
    if clean_stdout or clean_stderr:
        return _WP_INSTALL_STATE_UNAVAILABLE

    # An empty or diagnostic negative result is not enough to authorize installation: it can
    # equally be an unavailable WP-CLI/database transport.  Route the query
    # through ``wp db`` (which deliberately skips the web-container CLI
    # preflight) and accept only a well-formed success result.
    try:
        database = wpcli(
            ["db", "query", "SELECT 1", "--skip-column-names"],
            instance=instance, check=False, capture=True, timeout=timeout,
        )
    except Exception:
        return _WP_INSTALL_STATE_UNAVAILABLE
    db_returncode = getattr(database, "returncode", None)
    db_stdout = getattr(database, "stdout", None)
    db_stderr = getattr(database, "stderr", None)
    if (isinstance(db_returncode, bool) or not isinstance(db_returncode, int) or
            not isinstance(db_stdout, str) or not isinstance(db_stderr, str) or
            db_returncode != 0 or db_stdout.strip() != "1"):
        return _WP_INSTALL_STATE_UNAVAILABLE
    return _WP_INSTALL_STATE_UNINSTALLED


def _wp_install_state_refusal() -> dict:
    """Return the typed, redacted, write-free install-state refusal envelope."""
    return {
        "ok": False,
        "mutated": False,
        "error": {
            "code": "instance_install_state_unavailable",
            "message": (
                "could not verify whether WordPress is installed; retry "
                "`sb ensure --project-dir <project-dir>` after the instance "
                "is reachable"
            ),
        },
    }


def _external_vendor_mount_targets(plugin_sources: list[str],
                                  mounted_sources: list[str]) -> list[str]:
    """Resolve declared source ``vendor`` links not covered by existing binds."""
    mounted = []
    for raw in mounted_sources:
        try:
            mounted.append(Path(raw).resolve())
        except (OSError, RuntimeError):
            continue

    targets = []
    for raw in plugin_sources:
        try:
            source = Path(raw).resolve()
            vendor = source / "vendor"
            if not vendor.is_symlink():
                continue
            target = vendor.resolve(strict=True)
        except (OSError, RuntimeError):
            raise OSError(
                "local plugin vendor symlink target is unavailable"
            ) from None
        if not target.is_dir() or not os.access(target, os.R_OK | os.X_OK):
            raise OSError(
                "local plugin vendor symlink target is not a readable directory"
            )
        if any(target.is_relative_to(root) for root in mounted):
            continue
        targets.append(str(target))
    return list(dict.fromkeys(targets))


def _resolve_reconcile_server(cfg: dict, name: str, pconf: dict,
                              existing: dict | None, *, before_effects: bool = True) -> str:
    """Resolve the desired web server for apply/ensure, refusing declared server changes.

    ``before_effects`` says no step of this run has changed anything yet. `sb server` takes no
    project lock, so it can land after the early check; a later refusal must not claim otherwise.
    """
    sc = _core()
    outcome = ("No state was changed." if before_effects else
               "Earlier steps of this run may have changed local state; check it before rerunning.")
    block = (resolve_instances(cfg).get(name) or {}) if cfg else {}
    current = block.get("server") or (existing.get("server") if existing else None)
    current = _valid_server(current) if current else None
    declared = _valid_server(pconf.get("server")) if pconf.get("server_declared") else None
    desired = declared or current or "nginx"
    if declared is not None and current and declared != current:
        if "herd" in (current, desired):
            msg = (
                f"apply_server_change_refused: cannot change web server from '{current}' "
                f"to '{desired}' for instance '{name}'. {outcome} "
                "A herd crossing is a re-provision that deletes the DB and files and "
                "needs its own plan."
            )
        else:
            msg = (
                f"apply_server_change_refused: cannot change web server from '{current}' "
                f"to '{desired}' for instance '{name}'. {outcome} "
                f"Run `sb server {name} {desired}` on the host that runs this instance to switch servers "
                f"(it does not verify the result or roll back; check the site after), "
                f"or set the project's `server` to '{current}' if that is what you want."
            )
        err = sc.ConfigError(msg)
        err.code = "apply_server_change_refused"
        raise err
    return _valid_server(desired)


def _build_instance_block(cfg: dict, name: str, root: str, pconf: dict,
                          ports: dict, server: str) -> dict:
    """Construct the sandbox.local.yml `instances.<name>` block from a project's
    resolved config. Captures ports, server, version pins, wp-config constants,
    the multisite flag, and any extra bind-mounts. Shared by ensure_instance
    (first boot) and cmd_apply_config (in-place reconcile) so both render the
    SAME block — the single source of truth for what compose generates."""
    php_v = pconf.get("phpVersion")
    wp_v = pconf.get("wpVersion")
    block = {
        "wordpress_port": ports["wordpress_port"],
        "db_port": ports["db_port"],
        "mailpit_port": ports["mailpit_port"],
        "server": server,
        "admin": {"site_title": f"Sandbox {name}"},
    }
    if server == "herd":
        # Herd serves the linked dir at <name>.test — that domain IS the URL.
        block["domain"] = _herd_domain(name)
    # Store version pins (not a baked image) so the image resolves
    # server-aware at compose time and `wp core download` honors wpVersion.
    if php_v:
        block["php_version"] = str(php_v)
    if wp_v:
        block["wp_version"] = str(wp_v)
    # Persist the normalized, immutable project declaration as a detached
    # ordinary mapping.  The explicit presence check is important: omission
    # preserves the historical instance block and therefore its compose
    # output, cache identity, and readiness behavior exactly.
    if "phpExtensions" in pconf and pconf.get("phpExtensions") is not None:
        block["php_extensions"] = _json_safe_php_extensions(
            pconf.get("phpExtensions"))
    # Persist the normalized lifecycle declaration beside the instance so a
    # host-side activation gateway can make an explicit, read-only decision
    # without re-reading project source or inventing Docker arguments. Omitted
    # project declarations retain the historical always-on behavior, unless a
    # trusted machine-local lifecycle opt-in already exists for this instance.
    # This keeps local review/benchmark policy durable across apply without
    # forcing that policy into a project checkout.
    previous_block = (_local_yaml().get("instances", {}).get(name, {}) or {})
    lifecycle = (pconf.get("instanceLifecycle")
                 if "instanceLifecycle" in pconf and pconf.get("instanceLifecycle") is not None
                 else previous_block.get("instance_lifecycle"))
    if lifecycle is not None:
        block["instance_lifecycle"] = dict(lifecycle)
        if block["instance_lifecycle"].get("mode") == "idle_stop" and block["instance_lifecycle"].get("wakeOnRequest") is True:
            import secrets
            previous_route = previous_block.get("activation_route")
            if isinstance(previous_route, dict) and previous_route.get("id") and previous_route.get("token"):
                block["activation_route"] = dict(previous_route)
            else:
                block["activation_route"] = {
                    "id": f"ar_{secrets.token_hex(16)}",
                    "token": secrets.token_urlsafe(32),
                }
    # Re-use only the previous adapter-produced identities.  These are not
    # project inputs and are never invented here; retaining them lets an
    # explicitly materialized child-image plan survive a later apply while a
    # changed requirement naturally invalidates it via the planner digest.
    _previous_block = previous_block
    # A plan digest is a fingerprint of the complete extension requirement set.
    # Do not feed a prior plan back as an expectation when a project has just
    # added, removed, or changed ``phpExtensions``; the planner must derive the
    # new digest and materialize/reuse the matching child images. Parent image
    # digests remain reusable independently of the requirement fingerprint.
    extension_requirements_match = (
        block.get("php_extensions") is not None and
        block.get("php_extensions") == _previous_block.get("php_extensions")
    )
    for _extension_key in (
            "php_extension_parent_digest", "php_extension_parent_digests",
            "php_extension_parent_images", "php_extension_digest", "wpcli_image_digest", "platform",
            "architecture"):
        if _extension_key == "php_extension_digest" and not extension_requirements_match:
            continue
        if (_previous_block.get(_extension_key) is not None and
                _extension_key not in block):
            block[_extension_key] = _json_safe_php_extensions(
                _previous_block[_extension_key])
    # Project wp-config constants + multisite flag live in the instance
    # block so compose regeneration (every `sb` invocation) keeps rendering
    # them into WORDPRESS_CONFIG_EXTRA — that's what survives down/up.
    wp_config = dict(pconf.get("config") or {})
    wp_cron = pconf.get("wpCron") or {"enabled": False}
    block["wp_config"] = {
        **wp_config,
        # Persist the normalized policy as the runtime constant so every
        # generated compose file and OLS/Herd literal pin stays in sync.
        "DISABLE_WP_CRON": not bool(wp_cron.get("enabled")),
    }
    if pconf.get("multisite"):
        block["multisite"] = pconf["multisite"]
    # Published ports stay on loopback unless the project (or its override)
    # asks for every interface. The project loader validates the value and
    # drops machine-wide and deployed-copy values before anything is written
    # (`resolve_expose_to_network`, sandbox/config/wordpress.py); only an
    # explicit true counts.
    # The block is rebuilt when ensure creates or resumes an instance and on
    # every `sb apply`; an `sb ensure` of an instance that is already up
    # returns before this, so a change takes effect through `sb apply`.
    if pconf.get("exposeToNetwork") is True:
        block["expose_to_network"] = True
    # Object-cache sidecars (Redis, Memcached) on the instance's Compose
    # network. `sb up` starts the declared sidecars and removes old ones.
    if pconf.get("objectCache"):
        if server == "herd":
            raise _core().ConfigError("objectCache requires a Docker WordPress server")
        block["object_cache"] = list(pconf["objectCache"])
    # Local proxy TLD (sandbox.config.json `tld`, default tst). Persisted so the
    # MCP server + every `sb` invocation match a domain against its own TLD.
    block["tld"] = pconf.get("tld") or PROXY_TLD

    # Preserve a domain already assigned to this instance (by `domains setup` or
    # secure-at-create) so a re-ensure/apply doesn't drop it — otherwise the
    # proxy route + WP's https URL silently revert to localhost on the next run.
    if server != "herd":
        _prev = _local_yaml().get("instances", {}).get(name, {})
        if _prev.get("domain"):
            block["domain"] = _prev["domain"]
            if _prev.get("tld"):
                block["tld"] = _prev["tld"]

    # Extra hostnames this instance answers on. Declared in the project's
    # sandbox.config.json, so they follow the project to a remote and are
    # re-rendered into the Caddyfile, the cert SANs, and WORDPRESS_CONFIG_EXTRA
    # on every apply. Validated strictly here — a typo should fail the apply
    # that introduced it, not degrade quietly into an unroutable hostname.
    # An explicit empty list is a removal; omission preserves what is there.
    if "aliases" in pconf and pconf.get("aliases") is not None:
        _aliases = normalize_aliases(pconf.get("aliases"),
                                     primary=block.get("domain"), strict=True)
        if _aliases:
            block["aliases"] = _aliases
    else:
        _prev_aliases = _local_yaml().get("instances", {}).get(name, {}).get("aliases")
        if _prev_aliases:
            block["aliases"] = normalize_aliases(_prev_aliases,
                                                 primary=block.get("domain"))

    # Collect source paths that need extra Docker bind-mounts — any mapping
    # source or local plugin path outside plugins_home won't be visible
    # inside the container, so symlinks there are dangling and WP skips them.
    plugins_home_p = _plugins_home(cfg).resolve()
    root_p = Path(root)
    _extra: list[str] = []
    _vendor_sources: list[Path] = []
    _plugin_sources: list[str] = []
    for _kind, _entries in (
            ("plugin", list(pconf.get("plugins") or [])),
            ("theme", list(pconf.get("themes") or []))):
        for _entry in _entries:
            if _entry == ".":
                _src = root_p
            elif (isinstance(_entry, str)
                  and not _remote_package_source(_entry)
                  and ("/" in _entry or _entry.startswith((".", "~")))):
                _src = Path(_entry).expanduser()
                if not _src.is_absolute():
                    _src = (root_p / _entry).resolve()
                _src = _src.resolve()
            else:
                continue
            if _src.exists():
                _plugin_sources.append(str(_src.resolve()))
                if _kind == "plugin":
                    _vendor_sources.append(_src.resolve())
            if _src.exists() and not _src.resolve().is_relative_to(plugins_home_p):
                _extra.append(str(_src))
    for _source_map in (pconf.get("mappings") or {},
                        pconf.get("mappings_inactive") or {}):
        for _src_raw in _source_map.values():
            _src = Path(str(_src_raw)).expanduser()
            if not _src.is_absolute():
                _src = (root_p / _src).resolve()
            _src = _src.resolve()
            if _src.exists():
                _plugin_sources.append(str(_src))
                if not _src.is_relative_to(plugins_home_p):
                    _extra.append(str(_src))
    # Spec 010: canonical plugin map — every LOCAL-path source (active, inactive,
    # or on-demand) needs a bind-mount so the symlink resolves / the on-demand
    # mu-plugin can read+zip it inside the container.
    for _e in (pconf.get("plugins_resolved") or {}).values():
        _si = _e.get("source") or {}
        if _si.get("kind") != "path" or not _si.get("value"):
            continue
        _src = Path(str(_si["value"])).expanduser()
        if not _src.is_absolute():
            _src = (root_p / _src).resolve()
        _src = _src.resolve()
        if _src.exists():
            _plugin_sources.append(str(_src))
            _vendor_sources.append(_src)
            if not _src.is_relative_to(plugins_home_p):
                _extra.append(str(_src))
    _extra.extend(_external_vendor_mount_targets(
        _plugin_sources, [str(plugins_home_p), *_extra],
    ))
    extra_mounts = _workspace_source_mounts(root_p, _extra)
    compose_mount_roots = [plugins_home_p, *(Path(path).resolve() for path in extra_mounts)]
    for _plugin_src in dict.fromkeys(_vendor_sources):
        _vendor_link = _plugin_src / "vendor"
        if not _vendor_link.is_symlink():
            continue
        try:
            _vendor_target = _vendor_link.resolve()
        except (OSError, RuntimeError):
            _vendor_target = None
        if (_vendor_target is not None and _vendor_target.exists() and
                any(_vendor_target.is_relative_to(mount_root)
                    for mount_root in compose_mount_roots)):
            continue
        if _vendor_target is None:
            _target_detail = "cannot be resolved on the host"
        elif not _vendor_target.exists():
            _target_detail = f"points to missing host path {_vendor_target}"
        else:
            _target_detail = f"resolves to {_vendor_target}, outside the mounts"
        print(
            f"warning: plugin vendor symlink {_vendor_link} {_target_detail}; "
            "its dependency target is unavailable from this instance's "
            "Compose mounts, "
            "so vendor/autoload.php may be unavailable in the container. "
            "Keep vendor/ under a mounted plugin source root.",
            file=sys.stderr,
        )
    if extra_mounts:
        block["extra_mounts"] = extra_mounts

    # Preserve secrets minted at install time. They live in the instance block
    # (written by save_local_bridge_token / save_local_app_password /
    # save_local_autologin_token), but this function rebuilds the block from
    # config alone — so without carrying them over, every ensure/apply/onboard
    # rewrite would drop them, breaking the wp-admin snapshot bridge
    # (bridge_token), MCP REST auth (app_password), and the autologin link.
    _prev = _local_yaml().get("instances", {}).get(name, {})
    for _secret in ("bridge_token", "app_password", "autologin_token"):
        if _prev.get(_secret) and not block.get(_secret):
            block[_secret] = _prev[_secret]
    return block


def _remote_package_source(value: object) -> bool:
    """True for supported network package declarations, never host paths."""
    return bool(
        isinstance(value, str)
        and re.match(r"^https?://", value.strip(), flags=re.IGNORECASE)
    )


def _workspace_source_mounts(root: Path, sources: list[str]) -> list[str]:
    """Anchor nested WordPress binds at the top-level directories refresh preserves."""
    root = root.resolve()
    if root.parent != (BASE / "deploy-src").resolve():
        return list(dict.fromkeys(sources))

    mounts = []
    for value in sources:
        source = Path(value)
        if source.is_relative_to(root):
            parts = source.relative_to(root).parts
            # Publication preserves shared top-level directories. Mounting the
            # checkout itself would expose the entire tree and may be unreadable
            # to the web user when the workspace root was created owner-only.
            if len(parts) > 1 and parts[0] != ".git":
                value = str(root / parts[0])
        mounts.append(value)
    return list(dict.fromkeys(mounts))


def _desired_source_mounts(cfg: dict, root: str, pconf: dict) -> list[str] | None:
    """Derive the current project-config source policy without creating paths."""
    defaults = cfg.get("defaults", {}) or {}
    raw_plugins_home = defaults.get("plugins_home", "") or "./plugins"
    try:
        plugins_home = Path(str(raw_plugins_home)).expanduser()
        if not plugins_home.is_absolute():
            plugins_home = ROOT / plugins_home
        plugins_home = plugins_home.resolve()
        if not plugins_home.is_dir() or not os.access(plugins_home, os.R_OK | os.X_OK):
            raise OSError("plugins home is unavailable")
        root_path = Path(root)
        sources: list[str] = []
        plugin_sources: list[str] = []

        def add_if_external(value: object) -> None:
            source = Path(str(value)).expanduser()
            if not source.is_absolute():
                source = (root_path / source).resolve()
            source = source.resolve()
            # A declared local path is part of the policy even when it is not
            # an extra bind (for example, it lives below plugins_home).  Do not
            # silently drop a missing or unreadable declaration and let a ready
            # instance look safe against a weakened desired set.
            if not source.exists() or not os.access(source, os.R_OK):
                raise OSError("declared local source is unavailable")
            plugin_sources.append(str(source))
            if not source.is_relative_to(plugins_home):
                sources.append(str(source))

        for entry in list(pconf.get("plugins") or []) + list(pconf.get("themes") or []):
            if entry == ".":
                add_if_external(root_path)
            elif (isinstance(entry, str)
                  and not _remote_package_source(entry)
                  and ("/" in entry or entry.startswith((".", "~")))):
                add_if_external(entry)
        for value in (pconf.get("mappings") or {}).values():
            add_if_external(value)
        for value in (pconf.get("mappings_inactive") or {}).values():
            add_if_external(value)
        for entry in (pconf.get("plugins_resolved") or {}).values():
            source = entry.get("source") or {}
            if source.get("kind") == "path" and source.get("value"):
                add_if_external(source["value"])
        sources.extend(_external_vendor_mount_targets(plugin_sources, [str(plugins_home), *sources]))
        return [str(plugins_home), *_workspace_source_mounts(root_path, sources)]
    except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
        return None


def _running_service_states(name: str) -> dict[str, str] | None:
    """State per Compose service that `compose ps` lists; None when unreadable."""
    result = compose(
        "ps", "--format", "json", instance=name, check=False, capture=True,
    )
    if getattr(result, "returncode", 1) != 0:
        return None
    rows, readable = _compose_ps_rows(getattr(result, "stdout", ""))
    if not readable:
        return None
    return {row["Service"]: row["State"].lower() for row in rows}


def _database_volume_exists(name: str) -> bool:
    """Whether the engine confirms the volume that holds this instance's database."""
    volume = f"{project_name(name)}_db_data"
    result = exec_docker("volume", "inspect", "--format", "{{.Name}}", volume)
    return (result is not None and getattr(result, "returncode", 1) == 0
            and (result.stdout or "").strip() == volume)


def _assert_apply_runtime_dependencies(name: str, server: str,
                                       error_factory=RuntimeError) -> None:
    """Have a running database before apply writes state, or refuse.

    A stack with neither web tier nor database running is only stopped, when
    its database volume is still there. It is started once with `sb up`, as
    `sb ensure` does. Without that proof, and when a web tier runs without its
    database, apply refuses: the database may be gone, and `up` would put a new
    empty one behind the site.
    """
    if server == "herd":
        return
    states = _running_service_states(name)
    if states is not None and "running" not in (states.get("db"), states.get("wp"),
                                                states.get("nginx")):
        if not _database_volume_exists(name):
            raise error_factory(
                f"apply blocked for instance '{name}': its containers are stopped and its "
                "database volume could not be confirmed; no state was changed and `sb apply` "
                "will not create or replace that volume. `sb up --instance "
                f"{name}` creates an empty one if it is gone: run it only when that is fine, "
                "or restore a snapshot after it, then rerun `sb apply`."
            )
        info(f"apply: instance '{name}' is stopped; starting it first…")
        failure = _start_stopped_instance(name)
        if failure is not None:
            raise error_factory(
                f"apply blocked for instance '{name}': its containers are stopped and "
                f"`sb up` could not start them: {failure}. The project config was not "
                "applied. Fix that, then rerun `sb apply`."
            )
        states = _running_service_states(name)
    if states is None:
        raise error_factory(
            f"apply blocked for instance '{name}': runtime dependency state is "
            "unavailable; no state was changed. Run `sb status --instance "
            f"{name} --json`; if the stack is stopped, run `sb up --instance "
            f"{name}` to restore the existing runtime before retrying."
        )
    if states.get("db") != "running":
        observed = states.get("db") or "missing"
        raise error_factory(
            f"apply blocked for instance '{name}': required database service "
            f"'db' is {observed}; no state was changed and `sb apply` will not "
            "create or replace its database volume. Inspect `sb status "
            f"--instance {name} --json` and restore the existing database "
            f"runtime with `sb up --instance {name}` or restore a snapshot "
            "before retrying. For a disposable review stack, use `sb ensure "
            "--project-dir <project-dir> --label recovery --create --local` "
            "to provision a separate database without replacing this one."
        )


def _mount_drift_detail(drift: object) -> str:
    """Render bounded drift counts (never paths) for the refusal message."""
    if not isinstance(drift, Mapping):
        return ""
    parts = []
    for key, text in (("missing", "declared source(s) not mounted"),
                      ("undeclared", "mounted source(s) not declared"),
                      ("writable", "declared source(s) mounted writable"),
                      ("duplicate", "source(s) mounted twice")):
        count = drift.get(key)
        if type(count) is int and count > 0:
            parts.append(f"{count} {text}")
    service = drift.get("service")
    if not parts:
        return ""
    where = f" on service {service}" if isinstance(service, str) and service.isidentifier() else ""
    return f" ({', '.join(parts)}{where})"


def _undeclared_mount_note(drift: object) -> str:
    """Say that `sb apply` unmounts a source the project does not declare."""
    count = drift.get("undeclared") if isinstance(drift, Mapping) else None
    if type(count) is not int or count < 1:
        return ""
    return (". That removes the undeclared mount(s): to keep a paired plugin mounted, "
            "first add its path to `plugins` in sandbox.config.json or "
            "sandbox.config.override.json")


def _start_stopped_instance(instance: str, timeout: int = 300) -> str | None:
    """Run `sb up` for one stopped instance.

    None when it exited cleanly, otherwise why it did not: the typed error
    `sb up --json` prints, so the caller's refusal can name the cause.
    """
    try:
        result = subprocess.run(
            [str(ROOT / "sb"), "up", "--instance", instance, "--json"],
            capture_output=True, text=True, timeout=timeout, check=False,
            start_new_session=True,
        )
    except subprocess.TimeoutExpired:
        return f"`sb up` did not finish within {timeout} seconds"
    except (OSError, subprocess.SubprocessError) as exc:
        return f"`sb up` could not run ({type(exc).__name__})"
    if result.returncode == 0:
        return None
    return _start_failure_detail(result)


def _start_failure_detail(result) -> str:
    """The bounded, redacted reason a failed `sb up --json` gave."""
    from sandbox.services.redaction import redact_text
    detail = ""
    for line in reversed((result.stdout or "").splitlines()):
        try:
            error = json.loads(line).get("error")
        except (ValueError, AttributeError):
            continue
        if isinstance(error, Mapping):
            detail = f"{error.get('code')}: {error.get('message')}"
            break
    if not detail:
        lines = [line for line in (result.stderr or "").splitlines() if line.strip()]
        detail = next((line for line in reversed(lines) if "error:" in line.lower()),
                      lines[-1] if lines else "")
    detail = " ".join(redact_text(detail).split())
    return detail[:600] or f"`sb up` exited {result.returncode} without a message"


def _mount_attestation_refusal(code: object, project_dir: str,
                               instance_name: str,
                               label: str = "default", drift: object = None,
                               start_failure: str | None = None) -> dict:
    """Return a bounded ready-path refusal with an explicit safe remedy."""
    if code not in {"instance_mount_drift", "instance_mount_state_unavailable",
                    "instance_runtime_stopped"}:
        code = "instance_mount_state_unavailable"
    selector = f" --label {label}" if label != "default" else ""
    remedy = f"sb apply --project-dir {project_dir}{selector}"
    message = (
        "the existing Sandbox instance containers are stopped and `sb up` "
        + (f"could not start them: {start_failure}. Fix that, then rerun `sb ensure "
           f"--project-dir {shlex.quote(str(project_dir))}{selector}`" if start_failure else
           f"could not start them; run `sb up --instance {instance_name}` to see "
           "the failure, then retry ensure")
        if code == "instance_runtime_stopped" else
        "live Sandbox source mounts do not match the declared policy"
        f"{_mount_drift_detail(drift)}; run `{remedy}` to reconcile"
        f"{_undeclared_mount_note(drift)}"
        if code == "instance_mount_drift" else
        "live Sandbox source mount state is unavailable; "
        f"instance identity is name={instance_name}, project={project_dir}, "
        f"label={label}; "
        f"if the runtime still exists run `{remedy}`, otherwise delete the stale "
        f"record with `sb instance delete {instance_name} --yes` "
        "(add `--remote NAME` "
        "when operating a remote host)"
    )
    return {"ok": False, "mutated": False,
            "error": {"code": code, "message": message}}


def _auto_heal_wp_url(name: str, *, expected_url: str | None = None) -> bool:
    """Reconcile WordPress with the currently reachable browser URL.

    The persisted clean hostname is not authoritative: a host ingress can be
    intercepted by an engine-owned wildcard listener after a restart.  When
    ``site_url`` falls back to the published localhost port, update both WP
    options so opening that fallback does not immediately redirect back to the
    dead hostname.
    """
    cfg = load_config()
    ic = resolve_instances(cfg).get(name) or {}
    expected = expected_url if expected_url is not None else site_url(
        ic, timeout=5.0, retry=True)
    if not expected.startswith(("http://", "https://")):
        return False

    current = {}
    for option in ("home", "siteurl"):
        result = wpcli(["option", "get", option], instance=name,
                       check=False, capture=True, timeout=15)
        current[option] = (
            (getattr(result, "stdout", "") or "").strip()
            if getattr(result, "returncode", 1) in (0, None) else None
        )
    if all(value == expected for value in current.values()):
        if _multisite_mode(ic):
            _update_multisite_domain(name, expected)
        return False

    if expected.startswith("https://"):
        _write_ssl_muplugin(name)
    else:
        _write_loopback_muplugin(name)

    failed = []
    for option in ("home", "siteurl"):
        result = wpcli(["option", "update", option, expected], instance=name,
                       check=False, capture=True, timeout=15)
        if getattr(result, "returncode", 1) not in (0, None):
            failed.append(option)

    if not failed:
        for option in ("home", "siteurl"):
            result = wpcli(["option", "get", option], instance=name,
                           check=False, capture=True, timeout=15)
            value = (getattr(result, "stdout", "") or "").strip()
            if (getattr(result, "returncode", 1) not in (0, None)
                    or value != expected):
                failed.append(option)

    if failed:
        info(f"{name}: could not confirm WP home/siteurl URL repair; "
             "the advertised-route check will determine readiness")
        return False

    if _multisite_mode(ic):
        _update_multisite_domain(name, expected)

    info(f"{name}: auto-healed WP url → {expected}")
    return True


def _refresh_registered_url(sc, root: str, label: str, existing: dict,
                            cfg: dict, *, expected_url: str | None = None) -> dict:
    """Re-record the instance URL from live state on the ready fast path.

    A clean URL can be assigned AFTER an instance was registered — `./sb domains
    setup` on an existing stack is the normal case. Without this, ensure keeps
    returning the recorded `http://localhost:<port>` forever, and every caller
    that trusts it (`.wp-env-port`, MCP, E2E config) stays on the per-port URL
    while the browser is served the clean one. site_url() returns the per-port
    URL itself when no routed domain is serving, so this never invents one.
    """
    name = existing.get("instance")
    resolved = resolve_instances(cfg).get(name) if name else None
    if not resolved:
        return existing
    fresh = expected_url if expected_url is not None else site_url(
        {k: v for k, v in resolved.items() if k != "url"})
    if not fresh:
        return existing
    # The persisted https clean URL is the only record that `sb secure` ran.
    # A failed proxy probe (e.g. during another instance's Caddy reload)
    # falls back to the per-port URL; writing that over the https URL would
    # permanently drop the instance's HTTPS block on the next Caddy regen.
    prior = existing.get("url")
    if (expected_url is None and _is_https_url(prior)
            and str(fresh).startswith("http://localhost:")):
        return existing
    block = _local_yaml().get("instances", {}).get(name, {})
    token = block.get("autologin_token", "")
    login_url = f"{fresh}/?sandbox_autologin={token}" if token else ""
    admin_url = f"{fresh}/wp-admin/"
    extra = {}
    # Record the clean hostname alongside the URL: consumers (domain status,
    # MCP, doctor) read the registry, and a URL alone leaves them re-deriving
    # or inventing an identity the instance is not actually serving.
    if block.get("domain"):
        extra["domain"] = block["domain"]
        if block.get("tld"):
            extra["tld"] = block["tld"]
    expected = {
        "url": fresh,
        "login_url": login_url,
        "admin_url": admin_url,
        **extra,
    }
    if all(existing.get(key, "") == value for key, value in expected.items()):
        return existing
    return sc.registry_put(
        root, label=label, instance=name, url=fresh,
        login_url=login_url, admin_url=admin_url, **extra,
    )


def ensure_instance(cfg: dict, project_dir: str, label: str = "default",
                    create: bool = False, php_version=None, wp_version=None,
                    config_label=None, config_file=None, creation_context=None,
                    expected_incarnation=None, runtime_selected=False) -> dict:
    """Ensure once; covered same-request calls return retained ownership only.

    ``runtime_selected`` is the runtime service saying it already chose
    Compose for this request (``--runtime docker`` included). Other callers
    (init, plugin-check, CI fan-out) get the native-runtime refusal below.
    """
    kwargs = dict(label=label, create=create, php_version=php_version,
                  wp_version=wp_version, config_label=config_label, config_file=config_file,
                  runtime_selected=runtime_selected)
    if creation_context is None:
        return _ensure_instance_impl(cfg, project_dir, **kwargs)
    from sandbox.server_config.creation_requests import (
        finish_creation_fields, lookup_creation_receipt, validate_creation_context,
    )
    context = validate_creation_context(creation_context)
    sc = _core()
    root = sc.load_project_config(project_dir, label=config_label or label,
                                  **({} if config_file is None else {'config_file': config_file}))['root']
    attempt = {'selected': False}
    try:
        result = _ensure_instance_impl(cfg, project_dir, **kwargs,
                                      creation_context=context,
                                      expected_incarnation=expected_incarnation,
                                      creation_attempt=attempt)
    except Exception:
        if not attempt['selected']:
            raise
        # A normal failure may complete the already committed relation. A kill
        # or interrupted child stays pending; storage failures never mask it.
        try:
            with sc.project_lock(root):
                record = sc.registry_get(root, label=label)
                proof = lookup_creation_receipt(record, context, expected_incarnation)
                if proof.get('ok') and proof['creation_receipt']['completion'] == 'pending':
                    sc.registry_put(root, label=label,
                        **finish_creation_fields(record, context, succeeded=False))
        except Exception:
            pass
        raise
    if result.get('lookup_only') or not attempt['selected']:
        return result
    with sc.project_lock(root):
        record = sc.registry_get(root, label=label)
        proof = lookup_creation_receipt(record, context, expected_incarnation)
        if not proof.get('ok'):
            return proof
        record = sc.registry_put(root, label=label,
            **finish_creation_fields(record, context, succeeded=result.get('ok') is not False))
        receipt = lookup_creation_receipt(record, context, expected_incarnation)['creation_receipt']
    return dict(result, creation_receipt=receipt)


def _refuse_unselected_native_runtime(sc, root, label, pconf) -> None:
    """Never build a Docker site for an instance or request that is not Compose.

    The runtime service selects the backend for ``sb ensure``; this guards the
    callers that reach this Compose path directly.
    """
    runtime = pconf.get("wordpressRuntime")
    runtime = runtime if isinstance(runtime, dict) else {}
    recorded = sc.registry_get(root, label=label) or {}
    recorded_runtime = recorded.get("wordpress_runtime")
    recorded_mode = (recorded_runtime.get("mode", "compose")
                     if isinstance(recorded_runtime, dict) else "compose")
    if recorded.get("instance"):
        if recorded_mode == "compose":
            return
        code, message = "runtime_mode_change", (
            f"instance '{recorded['instance']}' runs on the {recorded_mode} runtime, "
            "not Docker Compose; use ./sb ensure for it")
    elif runtime.get("reason") == "explicit_selection_required":
        code, message = "explicit_selection_required", (
            f"the project asks for the {runtime.get('requestedMode') or 'native'} "
            "WordPress runtime, which needs an explicit choice on this machine; run "
            "./sb ensure --runtime rexenv or --runtime docker. Nothing was created")
    elif runtime.get("mode", "compose") != "compose":
        code, message = "runtime_requires_ensure", (
            f"this project selects the {runtime.get('mode')} WordPress runtime; create "
            "it with ./sb ensure. Nothing was created")
    else:
        return
    error = sc.ConfigError(message)
    error.code = code
    raise error


def _ensure_instance_impl(cfg: dict, project_dir: str, label: str = "default",
                    create: bool = False, php_version: str | None = None,
                    wp_version: str | None = None,
                    config_label: str | None = None,
                    config_file: str | Path | None = None,
                    creation_context=None, expected_incarnation=None,
                    creation_attempt=None, runtime_selected=False) -> dict:
    from sandbox.commands.lifecycle import cmd_up, cmd_install
    """Create-if-missing: boot a per-directory instance for the project at
    `project_dir`, keyed by its canonical root + `label` in the registry.
    Idempotent — a second call for a ready (root, label) returns the existing
    record.

    `label` distinguishes multiple simultaneous instances of the SAME project
    root (multi-instance-per-root) — e.g. a `qa` label alongside `default`.
    Minting a NEW non-default label requires `create=True` (a mistyped label
    would otherwise silently build a whole extra stack); the `default` label
    always creates on first call, matching pre-multi-instance behavior.

    `php_version`/`wp_version`: when given, OVERRIDE the project's own
    sandbox.config.json `phpVersion`/`wpVersion` for this specific labelled
    instance — this is how a CI matrix cell's requested version (e.g.
    `strategy.matrix.php` or a `shivammathur/setup-php` step's
    `with.php-version`) takes priority over the project's default config
    (docs/ci-e2e-runner-spec.md §3.5/§3.6 "CI takes priority over
    sandbox.config"). Omit for the normal case — the project's own config
    applies unchanged.

    `config_label`: the key used to look up an optional
    `sandbox.config.<config_label>.json` override layer (docs/multi-instance-
    spec.md — per-label config). Defaults to `label` itself when omitted,
    which is right for durable labels (`qa`, `php81` ARE their own stable
    config key). The CI runner passes a SEPARATE, run-independent value here
    (a matrix-cell slug like `wp68-php84`) because its actual `label` is
    randomized per run (`ci-<runid>-...`, for concurrency-safe isolation) and
    a user could never pre-author a config file matching a random label."""
    import types
    sc = _core()
    config_kwargs = {} if config_file is None else {"config_file": config_file}
    pconf = sc.load_project_config(
        project_dir,
        label=config_label if config_label is not None else label,
        **config_kwargs,
    )
    if php_version:
        pconf = {**pconf, "phpVersion": php_version}
    if wp_version:
        pconf = {**pconf, "wpVersion": wp_version}
    root = pconf["root"]
    if not runtime_selected:
        _refuse_unselected_native_runtime(sc, root, label, pconf)

    # Instance names are project-scoped, but published ports and the rendered
    # runtime config are host-scoped. Matrix cells use distinct workspace roots
    # and would otherwise pass their per-project locks concurrently, selecting
    # the same free Mailpit/WordPress port before either registry write lands.
    # Docker observation is bounded but may still take several seconds.  Keep
    # it under this project's lock only: unrelated projects must not queue on
    # the global port-allocation lock before any port allocation is needed.
    ready_install_state = None
    with sc.project_lock(root):
        existing = sc.registry_get(root, label=label)
        if existing and existing.get("instance") and existing.get("status") != "pending":
            _resolve_reconcile_server(cfg, existing["instance"], pconf, existing)
        if creation_context is not None:
            from sandbox.server_config.creation_requests import (
                validate_resolved_context, reserve_creation_request, scope_key,
                request_key, lookup_creation_receipt, pending_receipts, replay_creation_result,
                CreationRequestError,
            )
            creation_context = validate_resolved_context(
                creation_context, pconf, label=label, create_allowed=bool(create),
                config_label=config_label,
            )
            if (pconf.get('wordpressRuntime') or {}).get('mode', 'compose') not in {'compose', 'owned_native'} or pconf.get('server') == 'herd':
                raise CreationRequestError('unsupported_capability')
            if expected_incarnation is not None and (existing or {}).get('instance_incarnation_id') != expected_incarnation:
                raise CreationRequestError('instance_incarnation_changed')
            guard = reserve_creation_request(scope_key(creation_context), request_key(creation_context), creation_context['operation_id'], creation_context['intent_digest'])
            if guard['state'] == 'existing':
                return replay_creation_result(existing, creation_context, expected_incarnation)
            if existing:
                if not existing.get('instance_incarnation_id'):
                    raise CreationRequestError('instance_identity_legacy')
                receipts = pending_receipts(existing, creation_context, existing['instance'], existing['instance_incarnation_id'], 'reused')
                existing = sc.registry_put(root, label=label, creation_receipts=receipts)
                creation_attempt['selected'] = True
        # Probe the Docker engine before the port allocator, local YAML, or
        # pending registry record can mutate state.  A stopped/unreachable
        # engine used to surface only after the first unbounded Compose call,
        # leaving ``ensure`` silent until its outer job timeout.  Herd is
        # host-served and must not require a Docker daemon.
        server_hint = _valid_server(
            (existing or {}).get("server") or pconf.get("server") or "nginx"
        )
        runtime_mode = (pconf.get("wordpressRuntime") or {}).get("mode", "compose")
        if server_hint != "herd" and runtime_mode != "owned_native":
            daemon = docker_daemon_preflight()
            if not daemon.get("ok"):
                error = sc.ConfigError(
                    str(daemon.get("message") or
                        "Docker daemon is unavailable; retry `sb ensure` after starting it.")
                )
                # Preserve the typed preflight code at the CLI boundary while
                # retaining ConfigError compatibility for older callers.
                error.code = str(daemon.get("code") or "docker_daemon_unavailable")
                raise error
        # The ready fast path must prove the live containers still expose the
        # exact source self-binds generated for this instance.  Do this before
        # port conflict reconciliation: that helper can write local config and
        # Compose, which a drift/unavailable refusal must never do.
        if existing and existing.get("status") == "ready":
            server = _valid_server(existing.get("server") or pconf.get("server") or "nginx")
            if server != "herd":
                desired_sources = _desired_source_mounts(cfg, root, pconf)
                attestation = (
                    attest_source_mounts(existing["instance"], str(server), desired_sources)
                    if desired_sources is not None else
                    {"ok": False, "code": "instance_mount_state_unavailable"}
                )
                start_failure = None
                if attestation.get("code") == "instance_runtime_stopped":
                    # A stopped, provisioned stack only needs the normal `up`
                    # path (which also recovers a pruned network); then prove
                    # the mounts again before reporting ready.
                    start_failure = _start_stopped_instance(str(existing["instance"]))
                    if start_failure is None:
                        attestation = attest_source_mounts(
                            existing["instance"], str(server), desired_sources)
                if not attestation.get("ok"):
                    return _mount_attestation_refusal(
                        attestation.get("code"), root,
                        str(existing.get("instance") or "unknown"), label,
                        drift=attestation.get("drift"), start_failure=start_failure,
                    )
            # A reachable setup screen is not proof that WordPress completed
            # its database install.  Observe install state while the project
            # lock is held, before acquiring the global port-allocation lock:
            # the latter may reconcile and persist ports, while an ambiguous
            # install observation must return with ``mutated:false`` first.
            if _instance_reachable(existing):
                ready_install_state = _wp_core_install_state(existing["instance"])
                if ready_install_state == _WP_INSTALL_STATE_UNAVAILABLE:
                    return _wp_install_state_refusal()

        with sc.project_lock(RUNTIME_DIR / ".instance-ports"):
            existing = sc.registry_get(root, label=label)
            # A remote or local host may retain a listener that is not represented
            # in the registry (for example a stale Mailpit container). Reconcile
            # ports before the ready fast path; otherwise ensure can report a
            # healthy HTTP container while the next compose up partially fails and
            # leaves WP's database network unusable.
            if creation_context is None:
                cfg = _resolve_port_conflicts(
                    cfg, instance_names={existing["instance"]}
                    if existing and existing.get("instance") else set())
            resolved_existing = (
                resolve_instances(cfg).get(existing.get("instance"))
                if existing and existing.get("instance") else None
            )
            ports_changed = bool(
                existing and resolved_existing and any(
                    resolved_existing.get(key) != existing.get(key)
                    for key in ("wordpress_port", "db_port", "mailpit_port")
                )
            )
            if existing and existing.get("status") == "ready" \
                    and not ports_changed and _instance_reachable(existing) \
                    and ready_install_state == _WP_INSTALL_STATE_INSTALLED:
                # Already up. If the config's version pins no longer match the
                # running instance's image, say so loudly — silently returning the
                # stale record would let tests run against a different WP/PHP than
                # the live site. Re-versioning in place is a tracked follow-up; for
                # now the instance must be recreated to apply a changed pin.
                _warn_version_drift(cfg, existing.get("instance"), pconf)
                if (str(existing.get("url") or "").startswith("http://localhost:")
                        and _proxy_sudoers_installed()
                        and _secure_at_create(cfg, existing["instance"])):
                    # A ready instance may have been created while the clean-URL
                    # proxy was unavailable.  Retry only this instance's route
                    # before returning it; do not require the machine-wide
                    # `domains setup` path or assign names to unrelated records.
                    cfg = load_config()
                route_cfg = resolve_instances(cfg).get(existing["instance"]) or existing
                # Proxy availability can change between observations. Reconcile,
                # prove and publish one selected URL within this ensure call.
                advertised_url = site_url(route_cfg, timeout=5.0, retry=True)
                _auto_heal_wp_url(existing["instance"], expected_url=advertised_url)
                if not _wait_reachable(
                        route_cfg, require_application_success=True,
                        canonical_url=advertised_url):
                    error = sc.ConfigError(
                        f"instance_route_unavailable: '{existing['instance']}' did not "
                        "answer successfully at its advertised URL; its state is retained.")
                    error.code = "instance_route_unavailable"
                    raise error
                return _refresh_registered_url(sc, root, label, existing, cfg,
                                               expected_url=advertised_url)

            if not existing and label != "default" and not create:
                known = [e["label"] for e in sc.registry_list_for_root(root)]
                raise sc.ConfigError(
                    f"no instance labelled '{label}' for {root} "
                    f"(existing labels: {known or 'none'}). Pass create=True / "
                    f"`--label {label}` deliberately to mint a new one.")

            # Resume a prior record for this (root, label) (a partial/failed boot,
            # or a stopped instance) by REUSING its name + ports rather than
            # deriving a fresh `<name>-2` and orphaning the half-built stack. Only
            # when there's no record at all do we allocate a new name + ports.
            if existing and existing.get("instance"):
                name = existing["instance"]
                resolved = resolve_instances(cfg).get(name) or existing
                ports = {
                    "wordpress_port": resolved["wordpress_port"],
                    "db_port": resolved["db_port"],
                    "mailpit_port": resolved["mailpit_port"],
                }
                preferred = pconf.get("port")
                if preferred is not None and preferred != ports["wordpress_port"]:
                    all_inst = resolve_instances(cfg)
                    used_others = {
                        inst[k] for oname, inst in all_inst.items() if oname != name
                        for k in ("wordpress_port", "db_port", "mailpit_port")
                    }
                    ports["wordpress_port"] = _next_free_port(preferred, used_others)
            else:
                taken = set(resolve_instances(cfg).keys())
                taken |= {e.get("instance") for e in sc.registry_all().values()
                          if e.get("instance")}
                name = _derive_instance_name(root, taken, label=label)
                ports = _pick_instance_ports(cfg, preferred_port=pconf.get("port"))

            all_inst = resolve_instances(cfg)
            used_others = {
                inst[k] for oname, inst in all_inst.items() if oname != name
                for k in ("wordpress_port", "db_port", "mailpit_port")
            }
            ports = _ensure_distinct_ports(ports, used_others)

            # A truly new authoritative record receives one opaque incarnation.
            # Existing records preserve their exact projection.  In particular,
            # a legacy record without these fields is not silently adopted by an
            # ordinary ensure/reconcile operation.
            server_config_identity = _server_config_registry_identity_fields(existing)

            if existing and existing.get("status") != "pending":
                server = _resolve_reconcile_server(cfg, name, pconf, existing, before_effects=False)
            else:
                server = _valid_server(pconf.get("server") or "nginx")
            php_v = pconf.get("phpVersion")
            wp_v = pconf.get("wpVersion")
            info(f"ensure_instance: {root} → instance '{name}' "
                 f"(WP={ports['wordpress_port']} server={server}"
                 f"{f' php={php_v}' if php_v else ''}{f' wp={wp_v}' if wp_v else ''})")

            if creation_context is not None and not existing:
                receipts = pending_receipts(None, creation_context, name, server_config_identity['instance_incarnation_id'], 'created')
                existing = sc.registry_put(root, label=label, instance=name, status='pending',
                    wordpress_port=ports['wordpress_port'], db_port=ports['db_port'],
                    mailpit_port=ports['mailpit_port'], server=server,
                    creation_receipts=receipts, **server_config_identity)
                creation_attempt['selected'] = True
            block = _build_instance_block(cfg, name, root, pconf, ports, server)

            # Resolve, materialize, and build extension images before writing
            # sandbox.local.yml, generating Compose, or booting a container.  A
            # fresh scaffold resolves trusted official parent digests through the
            # bounded Docker adapter; no hidden digest input is required.
            try:
                _prepared_extensions = prepare_php_extension_runtime(block, server)
                if _prepared_extensions is not None:
                    _persist_php_extension_runtime(block, _prepared_extensions)
            except (TypeError, ValueError) as exc:
                raise sc.ConfigError(str(exc)) from exc

            local = _local_yaml()
            local.setdefault("instances", {})[name] = block
            _write_local_yaml(local)

            # Record a 'pending' mapping BEFORE booting so a mid-boot crash leaves a
            # resumable record (the reuse branch above finds it) instead of an
            # orphan that forces the next run to a duplicate `<name>-2`.
            sc.registry_put(root, label=label, instance=name, status="pending",
                            wordpress_port=ports["wordpress_port"],
                            db_port=ports["db_port"],
                            mailpit_port=ports["mailpit_port"],
                            server=server, **server_config_identity)

            cfg = load_config()
            write_compose_files(cfg)

            ns = types.SimpleNamespace(resolved_instance=name)
            secured = False
            if server == "herd":
                # Host driver: link + isolate + secure replace the docker boot.
                _provision_herd(name, pconf)
            else:
                cmd_up(cfg, ns)
                # Secure-at-create: when the clean-URL proxy is already set up, give
                # the instance its https://<name>.<tld> BEFORE install so WP never
                # stores an http localhost URL (whose port leaks into redirects).
                # Single-site only; falls back to localhost otherwise.
                if _proxy_sudoers_installed() and _secure_at_create(cfg, name):
                    secured = True
                    cfg = load_config()
            cmd_install(cfg, ns)
            # A version-pinned bootstrap may need to repair an empty or partial
            # document root before WordPress can answer HTTP. Probe only after core
            # installation, otherwise the first ensure fails before repair starts.
            if server != "herd":
                web_running, missing_msg = _instance_web_services_running(name, server)
                if not web_running:
                    raise sc.ConfigError(
                        f"instance_backend_unavailable: '{name}' {missing_msg}; "
                        "its pending state is retained. Retry "
                        f"`./sb ensure --local --project-dir {shlex.quote(str(root))} --label {label}`.")
                if not _wait_http(ports["wordpress_port"]):
                    raise sc.ConfigError(
                        f"instance_backend_unavailable: '{name}' did not answer HTTP "
                        "after installation; its pending state is retained. Retry "
                        f"`./sb ensure --local --project-dir {shlex.quote(str(root))} --label {label}`.")
                # A fresh document root may not answer the proxy's route proof
                # until installation completes. Retry the same owned route now.
                if (_proxy_sudoers_installed()
                        and (not secured or site_url(resolve_instances(cfg)[name], timeout=5.0, retry=True).startswith("http://localhost:"))
                        and _secure_at_create(cfg, name)):
                    secured = True
                    cfg = load_config()
            if secured:
                _auto_heal_wp_url(name)
            # Multisite goes live only when the web tier reboots WITH the MULTISITE
            # constants that multisite-convert's marker (written inside cmd_install)
            # just enabled — and, when secured, with DOMAIN_CURRENT_SITE = <name>.
            # <tld> matching the network domain convert stored. Re-render compose +
            # recreate the web tier so multisite resolves in THIS pass (otherwise
            # wp-cli + HTTP 500 'Site not found' until the next boot). Plugin/theme
            # wiring below then runs against a working network.
            if server != "herd" and _multisite_mode(resolve_instances(cfg)[name]):
                write_compose_files(cfg)
                compose("up", "-d", "--force-recreate", "wp",
                        *(["nginx"] if server == "nginx" else []),
                        instance=name, check=False)
                if not _wait_reachable(resolve_instances(cfg)[name]):
                    raise sc.ConfigError(
                        f"instance_multisite_unavailable: '{name}' did not become "
                        "reachable after recreation; its pending state is retained.")
            _wire_project_plugins(name, root, pconf, error_factory=sc.ConfigError)
            _wire_project_themes(name, root, pconf)
            # Verify PHP extension planes only after the project is wired, so a
            # drift refusal leaves a mounted instance to inspect rather than one
            # stopped before its own plugin was linked.
            if server != "herd" and block.get("php_extensions") is not None:
                extension_status = php_extension_status(
                    resolve_instances(cfg)[name], instance=name,
                )
                drift = (extension_status or {}).get("drift", {})
                if drift.get("state") != "ready":
                    issues = drift.get("issues") or []
                    detail = "; ".join(
                        str(item.get("message")) for item in issues[:3]
                        if isinstance(item, dict) and item.get("message")
                    ) or f"PHP extension planes are not verified (state: {drift.get('state')})"
                    raise sc.ConfigError(
                        f"PHP extension verification blocked after ensure: {detail}")

            final_route = resolve_instances(cfg)[name]
            _base_url = site_url(final_route)
            # Plugin wiring and provider state can change the effective URL
            # after the earlier install-time pass. Reconcile both WordPress
            # URL options to the exact route we are about to accept.
            _auto_heal_wp_url(name, expected_url=_base_url)
            if not _wait_reachable(final_route, require_application_success=True,
                                   canonical_url=_base_url):
                _base_url = site_url(final_route, timeout=5.0, retry=True)
                if secured:
                    _auto_heal_wp_url(name, expected_url=_base_url)
                if not _wait_reachable(final_route, require_application_success=True,
                                       canonical_url=_base_url, timeout=30):
                    error = sc.ConfigError(
                        f"instance_route_unavailable: '{name}' did not answer at its "
                        f"advertised URL {_base_url}; its pending state is retained. "
                        "The site may still be warming up: retry "
                        f"`./sb ensure --local --project-dir {shlex.quote(str(root))} --label {label}`, "
                        f"or inspect `./sb status --instance {shlex.quote(name)}`.")
                    error.code = "instance_route_unavailable"
                    raise error

            # Spec 008: a newly provisioned instance gets both restore points only
            # after its project plugins/themes are in their final installed state.
            # `capture_install_snapshots` is idempotent, so resuming a pending
            # instance never replaces a clean baseline with later DB changes.
            from sandbox.commands.data import capture_install_snapshots
            capture_install_snapshots(name)

            # Read the autologin token that cmd_install just generated so we can
            # include login_url in the return value for the agent / human.
            _local_data = _local_yaml()
            _autologin = (_local_data.get("instances", {}).get(name, {})
                          .get("autologin_token", ""))
            # Report the instance's real browser URL: its clean https://<name>.<tld>
            # when secured (herd, or secure-at-create above), else localhost:<port>.
            _login_url = f"{_base_url}/?sandbox_autologin={_autologin}" if _autologin else ""

            return sc.registry_put(
                root,
                label=label,
                instance=name,
                url=_base_url,
                login_url=_login_url,
                admin_url=f"{_base_url}/wp-admin/",
                wordpress_port=ports["wordpress_port"],
                db_port=ports["db_port"],
                mailpit_port=ports["mailpit_port"],
                server=server,
                php_version=pconf.get("phpVersion"),
                wp_version=pconf.get("wpVersion"),
                source=pconf.get("source"),
                status="ready",
                **_server_config_attached_identity_fields(
                    dict(server_config_identity, **(existing or {})), server=server
                ),
            )


def apply_config(cfg: dict, project_dir: str, label: str | None = None,
                 config_file: str | Path | None = None, creation_context=None,
                 expected_incarnation=None) -> dict:
    """Reconcile a RUNNING instance with its project config — WITHOUT dropping
    the DB or uploads. This is the in-place counterpart to recreate_instance
    (which wipes data). Use it after editing sandbox.config.json (toggling
    TEMPLATELY_DEV_API / WP_DEBUG, adding a plugin/theme, enabling multisite).

    Steps:
      1. Rebuild the instance block from the current project config and persist
         it to sandbox.local.yml (constants land in WORDPRESS_CONFIG_EXTRA).
      2. Regenerate compose + `compose up -d --force-recreate` the web tier so
         the new env/mounts take effect. The DB volume is untouched, so no data
         loss; the WP entrypoint re-renders wp-config.php from the new env.
      3. Re-sync plugin/theme symlinks + installs (idempotent).
      4. Run multisite-convert if multisite was newly enabled (idempotent —
         _convert_multisite skips an already-converted network).

    Version pins (php/wp) that change are reflected in compose, but an ALREADY
    BOOTED container keeps its image until recreated; --force-recreate here
    re-pulls/recreates the web tier, so a new php_version pin DOES take effect.
    A changed wp_version needs `wp core download --force` (not done here to
    avoid surprising core swaps); we warn instead.

    Returns the updated registry record. Errors if the project has no instance
    yet (caller should ensure_instance first)."""
    import types
    sc = _core()
    config_kwargs = {} if config_file is None else {"config_file": config_file}
    pconf = sc.load_project_config(project_dir, **config_kwargs)
    root = pconf["root"]

    with sc.project_lock(root):
        existing = sc.registry_get(root, label=label)
        if not (existing and existing.get("instance")):
            if label is None and len(sc.registry_list_for_root(root)) > 1:
                known = [e["label"] for e in sc.registry_list_for_root(root)]
                raise sc.ConfigError(
                    f"'{root}' has multiple instances ({', '.join(known)}); "
                    f"pass label= to disambiguate.")
            raise sc.ConfigError(
                f"no instance for {root} yet — run ensure_instance first.")
        if creation_context is not None:
            from sandbox.server_config.creation_requests import lookup_creation_receipt, CreationRequestError
            if expected_incarnation is None:
                raise CreationRequestError('instance_incarnation_required')
            proof = lookup_creation_receipt(existing, creation_context, expected_incarnation)
            if not proof.get('ok'):
                raise CreationRequestError(proof['error']['code'])
            if proof['creation_receipt']['completion'] != 'succeeded':
                raise CreationRequestError('creation_request_unknown')
        name = existing["instance"]
        label = existing["label"]
        # Re-load with the RESOLVED label now known, so a per-label
        # sandbox.config.<label>.json layer (if present) applies correctly —
        # the first load above (label-less) only existed to find `root`.
        pconf = sc.load_project_config(
            project_dir, label=label, **config_kwargs,
        )
        if creation_context is not None:
            from sandbox.server_config.creation_requests import validate_resolved_context
            creation_context = validate_resolved_context(creation_context, pconf,
                label=label, create_allowed=creation_context['intent_fields']['create_allowed'])
        ports = {
            "wordpress_port": existing["wordpress_port"],
            "db_port": existing["db_port"],
            "mailpit_port": existing["mailpit_port"],
        }
        preferred = pconf.get("port")
        if preferred is not None and preferred != ports["wordpress_port"]:
            all_inst = resolve_instances(cfg)
            used_others = {
                inst[k] for oname, inst in all_inst.items() if oname != name
                for k in ("wordpress_port", "db_port", "mailpit_port")
            }
            ports["wordpress_port"] = _next_free_port(preferred, used_others)

        all_inst = resolve_instances(cfg)
        used_others = {
            inst[k] for oname, inst in all_inst.items() if oname != name
            for k in ("wordpress_port", "db_port", "mailpit_port")
        }
        ports = _ensure_distinct_ports(ports, used_others)
        server = _resolve_reconcile_server(cfg, name, pconf, existing)
        _assert_apply_runtime_dependencies(
            name, server, error_factory=sc.ConfigError,
        )

        # Detect whether multisite is being turned on now (was off in the live
        # block) so we can run the convert after the recreate.
        prior_local = _local_yaml()
        prev_block = (prior_local.get("instances", {}).get(name, {}))
        prev_ms = _multisite_mode(prev_block)
        rollback_snapshot = _capture_apply_rollback_state(
            name, cfg, existing, prior_local, prev_block,
        )

        # 1. Rewrite the instance block from the current config, then resolve
        # and build opted-in extension images before persisting it. A failed
        # parent pull/build therefore cannot touch the running stack.
        if creation_context is not None:
            from sandbox.server_config.creation_requests import reserve_creation_reconcile
            reserve_creation_reconcile(creation_context)
        block = _build_instance_block(cfg, name, root, pconf, ports, server)
        try:
            _prepared_extensions = prepare_php_extension_runtime(block, server)
            if _prepared_extensions is not None:
                _persist_php_extension_runtime(block, _prepared_extensions)
        except (TypeError, ValueError) as exc:
            # Do not rewrite the instance block or touch the running stack when
            # extension intent cannot be resolved/materialized safely.
            raise sc.ConfigError(str(exc)) from exc
        # Persisted state and Compose generation are part of the same
        # transaction boundary as the later web reconcile.  A failure in
        # either loader/generator after local YAML was written must restore the
        # exact prior state before surfacing the error.
        try:
            local = _local_yaml()
            local.setdefault("instances", {})[name] = block
            _write_local_yaml(local)

            # 2. Regenerate compose + recreate the web tier in place (no DB
            # drop). Herd has no web tier to recreate; its branch only re-pins
            # host configuration below.
            cfg = load_config()
            write_compose_files(cfg)
            inst_cfg = resolve_instances(cfg)[name]
            info(f"apply_config: reconciling '{name}' in place (no data loss)…")
        except Exception as exc:
            rollback = _restore_apply_rollback_state(
                rollback_snapshot, name, runtime_touched=False,
            )
            detail = str(exc)[:500]
            if rollback["ok"]:
                raise sc.ConfigError(
                    f"apply failed before web reconcile: {detail}; "
                    "rollback=succeeded (prior state and Compose artifact restored)"
                ) from exc
            rollback_detail = "; ".join(rollback.get("errors") or ())
            raise sc.ConfigError(
                f"apply failed before web reconcile: {detail}; "
                f"rollback=incomplete ({rollback_detail}); manual recovery required"
            ) from exc
        if server == "herd":
            _pin_wp_constants_in_config(name, inst_cfg)
            if wp_dir(name).exists():
                _write_host_runtime_muplugins(name)
                _remove_obsolete_builder_authoring_assets(name)
        else:
            # Apply owns only the PHP/web tier. ``_web_services`` also names
            # DB and Mailpit for a full boot; using it here (and allowing
            # dependency recreation) needlessly restarts stateful services.
            # Both selected web services are explicit, so ``--no-deps`` keeps
            # the database and mail capture containers untouched.
            _apply_services = ["wp"]
            if inst_cfg.get("server", "nginx") == "nginx":
                _apply_services.append("nginx")
            try:
                result = compose("up", "-d", "--no-deps", "--force-recreate",
                                 *_apply_services,
                                 instance=name, check=False)
                returncode = getattr(result, "returncode", 0)
                if returncode not in (None, 0):
                    detail = (getattr(result, "stderr", "") or
                              getattr(result, "stdout", "") or
                              f"exit {returncode}").strip()
                    raise RuntimeError(f"web reconcile failed: {detail[:240]}")
                web_reachable = _wait_reachable(inst_cfg)
                if not web_reachable:
                    # A running web tier may answer 5xx only because its plugin
                    # links still point at the previous mounts. They are wired
                    # below, so judge it after that. Wiring changes the site, so
                    # only a web tier that is proven to run gets that far.
                    running, missing = _instance_web_services_running(
                        name, server, require_proof=True)
                    if not running:
                        raise RuntimeError(
                            f"web reconcile did not become reachable: {missing}")
                announce_port_binding(name, inst_cfg)
                if inst_cfg.get("php_extensions", inst_cfg.get("phpExtensions")) is not None:
                    extension_status = php_extension_status(inst_cfg, instance=name)
                    drift = (extension_status or {}).get("drift", {})
                    if drift.get("state") != "ready":
                        issues = drift.get("issues") or []
                        detail = (issues[0].get("message")
                                  if issues and isinstance(issues[0], dict)
                                  else "PHP extension planes are not verified")
                        raise RuntimeError(
                            f"PHP extension verification blocked: {detail}")
            except Exception as exc:
                rollback = _restore_apply_rollback_state(
                    rollback_snapshot, name,
                )
                raise sc.ConfigError(_apply_web_failure(
                    str(exc)[:500], rollback, name, root, label)) from exc
            # Re-assert the SSL + mail mu-plugins (recreate may have reset
            # nothing, but keep them guaranteed-present like cmd_up does).
            if wp_dir(name).exists():
                _write_mail_muplugin(name)
                _write_loopback_muplugin(name)
                _write_dl_cache_muplugin(name)
                _write_ondemand_muplugin(name)   # spec 010 — on-demand local plugin sourcing
                _write_host_runtime_muplugins(name)  # specs 003/007 — host-file runtime tools
                _write_licensing_muplugin(name)  # spec 013 — cross-instance Pro license activation
                _remove_obsolete_builder_authoring_assets(name)

        # 3-5. Finish the reconciliation under the same rollback boundary as
        # the web recreate. Plugin/theme wiring and WordPress core commands can
        # fail after the new Compose/runtime state is live (for example a PHP
        # fatal during a pinned core update). Letting that exception escape
        # directly leaves sandbox.local.yml and the web tier on the new state
        # while the registry still describes the old one.
        try:
            # 3. Re-sync plugins + themes (idempotent symlinks + installs).
            # Record first what a rollback has to put back.
            wiring = rollback_snapshot["wiring"] = _capture_wiring_links(name, root, pconf)
            if server != "herd" and not web_reachable and (folders := _folders_wiring_would_remove(wiring)):
                # A link replaces these for good, and this site may still fail
                # after that. A reachable site is linked as it always was.
                raise RuntimeError(
                    "the site answers with an error, and linking the declared sources would remove files "
                    f"that a rollback cannot bring back: {', '.join(folders[:5])}"
                    f"{f' and {len(folders) - 5} more' if len(folders) > 5 else ''}; "
                    "move them out of the site, then run `sb apply` again")
            _wire_project_plugins(name, root, pconf, error_factory=sc.ConfigError, captured=wiring)
            _wire_project_themes(name, root, pconf)
            if server != "herd" and not web_reachable and not _wait_reachable(inst_cfg):
                raise RuntimeError(
                    "web reconcile did not become reachable, also after the "
                    f"declared plugins and themes were linked{_last_php_fatal(name)}")

            # 4. Multisite: convert if newly enabled. Skip if it was already a
            #    network (idempotent) or if the config still disables multisite.
            cur_ms = _multisite_mode(inst_cfg)
            if cur_ms and not prev_ms:
                info(f"apply_config: multisite newly enabled ({cur_ms}) — converting…")
                _convert_multisite(name, inst_cfg)
            elif cur_ms and prev_ms and cur_ms != prev_ms:
                info(f"⚠ multisite mode change {prev_ms}→{cur_ms} can't be applied "
                     f"in place — recreate the instance to switch network type.")

            # 5. Reconcile WordPress core itself. The instance block was
            # rewritten from pconf above, so a pin-vs-block comparison can
            # never disagree here — the only honest source of drift is the
            # LIVE `wp core version`, which nothing else in apply touches.
            core_state = _reconcile_wp_core(name, inst_cfg, pconf)
            if isinstance(core_state, dict) and core_state.get("error"):
                raise RuntimeError(
                    "WordPress core reconcile failed: "
                    f"{str(core_state['error'])[:240]}"
                )
        except Exception as exc:
            rollback = _restore_apply_rollback_state(
                rollback_snapshot, name,
            )
            # A plugin error is already bounded, and its fix is at the end.
            plugin_failures = getattr(exc, "plugin_failures", None)
            detail = str(exc) if plugin_failures else str(exc)[:500]
            error = sc.ConfigError(_apply_web_failure(detail, rollback, name, root, label))
            error.plugin_failures = plugin_failures
            raise error from exc

        # Re-derive from live state instead of reusing the recorded URL: a
        # clean URL assigned AFTER this instance was registered (e.g. by a later
        # `./sb domains setup`) must be picked up here, or ensure keeps handing
        # callers the stale localhost:<port> for the life of the instance.
        # site_url() falls back to that per-port URL on its own when no routed
        # domain is serving.
        base_url = (site_url(inst_cfg) or existing.get("url")
                    or f"http://localhost:{ports['wordpress_port']}")
        record = sc.registry_put(
            root,
            label=label,
            instance=name,
            url=base_url,
            status="ready",
            server=server,
            php_version=pconf.get("phpVersion"),
            wp_version=pconf.get("wpVersion"),
            source=pconf.get("source"),
            **_server_config_attached_identity_fields(existing, server=server),
        )
        # Report the core reconcile alongside the record (the registry stores
        # the PIN; this is what the site actually runs after this apply).
        if isinstance(record, dict) and core_state:
            record = {**record, "wp_core": core_state}
        return record


_PHP_FATAL = re.compile(r"PHP (Fatal|Parse) error:\s+(.*)")
_PHP_UNCAUGHT = re.compile(r"Uncaught ([A-Za-z_\\][\w\\]*)(?::| in /)", re.ASCII)
_PHP_LOCATION = re.compile(r" in (/[\w./@+-]+\.php)(?: on line |:)(\d+)\"?\s*$", re.ASCII)


def _last_php_fatal(name: str) -> str:
    """`; last PHP error: Fatal error (TypeError) at plugins/x/y.php:12 ...`, or empty.

    Only structured parts of the log line are shown. Its message is free text
    that can hold a secret no pattern recognises, so it stays in the log.
    """
    try:
        logs = compose("logs", "--no-color", "--tail", "200", "wp", instance=name,
                       check=False, capture=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return ""
    text = "\n".join(value for value in (getattr(logs, "stdout", ""), getattr(logs, "stderr", ""))
                     if isinstance(value, str))
    found = [match for match in map(_PHP_FATAL.search, text.splitlines()) if match]
    if not found:
        return ""
    kind, rest = found[-1].groups()
    summary = f"{kind} error"
    uncaught = _PHP_UNCAUGHT.match(rest)
    if uncaught:
        summary += f" ({uncaught.group(1)})"
    location = _PHP_LOCATION.search(rest)
    if location:
        path, line = location.groups()
        below = path.rpartition("/wp-content/")[2] if "/wp-content/" in path else Path(path).name
        summary += f" at {below}:{line}"
    return f"; last PHP error: {summary} (its text: `sb logs --instance {name}`)"


def _apply_web_failure(detail: str, rollback: Mapping, name: str, root: str,
                       label: str) -> str:
    """One apply failure message: cause, rollback outcome and the next command."""
    selector = f" --label {label}" if label != "default" else ""
    rerun = (f"Run `sb logs --instance {name}` to see why, fix it, then rerun "
             f"`sb apply --project-dir {shlex.quote(str(root))}{selector}`.")
    message = f"apply failed after web reconcile: {detail}; "
    if not rollback["ok"]:
        errors = "; ".join(rollback.get("errors") or ())
        return f"{message}rollback=incomplete ({errors}); manual recovery required. {rerun}"
    message += "rollback=succeeded (prior state and web runtime restored)"
    if rollback.get("wiring_started"):
        message += (". Plugin and theme links are restored; plugin activation, newly "
                    "installed packages and database changes are not undone")
    if rollback.get("site_unreachable_before"):
        message += (". The site did not answer before this apply either, so its "
                    f"problem is older than this change. {rerun}")
    return message


def _instance_running(name: str) -> bool:
    """True if the instance's `wp` web container reports running."""
    # Inventory is observational.  A stopped/unreachable Docker daemon must
    # not hang registry-wide commands such as `sb instances`; report the
    # instance as not running and let the caller render the unavailable state.
    return _instance_web_state(name) == "running"


def _instance_web_state(name: str) -> str | None:
    """``running`` or ``stopped`` for the instance's `wp` container; None when unknown.

    ``stopped`` means Docker answered and lists the `wp` container as exited or
    created (`compose stop` leaves it there). An engine that does not answer,
    a remote-only controller (spec 082, no engine to ask), an instance on a
    non-Compose runtime such as RexEnv, or no `wp` container at all is None,
    never ``stopped``.
    """
    if local_runtime_remote_only():
        return None
    try:
        runtime = (registry_find_instance(name) or {}).get("wordpress_runtime")
    except (OSError, ValueError, AttributeError):
        return None
    if isinstance(runtime, dict) and runtime.get("mode", "compose") != "compose":
        return None  # not a Compose stack (RexEnv): Docker cannot answer for it
    try:
        ps = compose("ps", "-a", "--format", "json", instance=name,
                     check=False, capture=True, timeout=5.0)
    except (OSError, subprocess.TimeoutExpired, SystemExit):
        # compose() refuses through die() (SystemExit) for runtimes it cannot run.
        return None
    if getattr(ps, "returncode", 1) != 0:
        return None
    rows, _readable = _compose_ps_rows(ps.stdout)
    states = {row["State"] for row in rows if row["Service"] == "wp"}
    if "running" in states:
        return "running"
    if states and states <= {"exited", "created"}:
        return "stopped"
    return None


def _instance_web_services_running(name: str, server: str = "nginx", *,
                                   require_proof: bool = False) -> tuple[bool, str]:
    """True if the instance's web-facing containers report running.
    Returns (True, '') if containers are running, or if container status
    cannot be inspected. Returns (False, error_msg) if inspect succeeds
    and shows required services are missing or exited. With ``require_proof``
    a state that cannot be read in full is (False, error_msg) too."""
    required = ["wp"]
    if server == "nginx":
        required.append("nginx")
    ps = compose("ps", "--all", "--format", "json", instance=name, check=False, capture=True)
    rows, readable = _compose_ps_rows(getattr(ps, "stdout", ""))
    states = {row["Service"]: row["State"] for row in rows}
    if require_proof and (getattr(ps, "returncode", 1) != 0 or not readable or not states):
        return False, f"the state of {' and '.join(required)} could not be read"
    if not states:
        return True, ""
    missing = [s for s in required if states.get(s) != "running"]
    if missing:
        details = [f"{s} ({states.get(s, 'not created')})" for s in missing]
        return False, f"web service(s) not running: {', '.join(details)}"
    return True, ""


def _capture_apply_rollback_state(name: str, cfg: dict, existing: dict,
                                  local: dict, prev_block: dict) -> dict:
    """Capture every controller-owned input needed for an in-place rollback.

    The snapshot is deliberately taken before ``sandbox.local.yml`` is
    rewritten or a web container is recreated.  It contains the previous
    resolved runtime inputs (including extension-image identities), the exact
    persisted local document, and the generated Compose artifact.  Database,
    uploads, and Mailpit are not touched or copied: apply owns only the web
    service set and rollback uses ``--no-deps`` as well.
    """
    prior_cfg = cfg
    try:
        prior_cfg = load_config()
    except Exception:
        # The caller's already-resolved cfg is the safest fallback if the
        # machine-level config is temporarily unreadable.
        prior_cfg = cfg
    try:
        prior_runtime = resolve_instances(prior_cfg).get(name)
    except Exception:
        prior_runtime = None
    compose_path = compose_file(name)
    compose_exists = compose_path.is_file()
    compose_bytes = compose_path.read_bytes() if compose_exists else None
    # Preserve the prior web-tier lifecycle state.  Apply owns only the web
    # services, so rollback must not turn a deliberately stopped disposable
    # instance into a newly-started one (or wait for reachability that was not
    # part of the pre-apply state).  A failed read is kept as ``None`` so the
    # existing best-effort restart path remains the conservative fallback.
    runtime_running = None
    try:
        probe = compose("ps", "--format", "json", instance=name,
                        check=False, capture=True, timeout=15)
        if getattr(probe, "returncode", 1) == 0:
            rows, readable = _compose_ps_rows(getattr(probe, "stdout", ""))
            running = any(row["Service"] in {"wp", "nginx"} and row["State"] == "running"
                          for row in rows)
            runtime_running = True if running else False if readable else None
    except Exception:
        runtime_running = None
    # A site that is already broken cannot be made reachable by a rollback, so
    # note it here; otherwise a complete rollback is reported as incomplete.
    site_reachable = None
    if runtime_running and (prior_runtime or {}).get("wordpress_port"):
        try:
            site_reachable = bool(_wait_reachable(prior_runtime, timeout=1))
        except Exception:
            site_reachable = None
    return {
        "local": copy.deepcopy(local),
        "compose_path": compose_path,
        "compose_exists": compose_exists,
        "compose_bytes": compose_bytes,
        "runtime": copy.deepcopy(prior_runtime or prev_block or {}),
        "registry": copy.deepcopy(existing),
        "server_config_identity": _server_config_identity_snapshot(existing),
        "runtime_running": runtime_running,
        "site_reachable": site_reachable,
    }


def _restore_apply_rollback_state(snapshot: dict, name: str,
                                  *, runtime_touched: bool = True) -> dict:
    """Restore persisted/runtime artifacts and reconcile only old web services.

    Each restoration step is attempted independently so a failed state-file
    write does not suppress a best-effort runtime recovery.  The returned
    envelope is safe to include in a stable operator error and explicitly
    distinguishes a complete rollback from a partial/failed one.
    """
    errors: list[str] = []
    registry_snapshot = snapshot.get("registry") or {}
    prior_identity = snapshot.get("server_config_identity")
    if prior_identity is None and registry_snapshot:
        try:
            prior_identity = _server_config_identity_snapshot(registry_snapshot)
        except (TypeError, ValueError):
            prior_identity = None
    if prior_identity is not None and registry_snapshot.get("root"):
        try:
            sc = _core()
            root = registry_snapshot["root"]
            label = registry_snapshot.get("label", "default")
            current = sc.registry_get(root, label=label)
            current_identity = _server_config_identity_snapshot(current)
            if current_identity != prior_identity:
                sc.registry_put(root, label=label, **prior_identity)
        except Exception:
            errors.append("server-config identity restore failed")
    try:
        _write_local_yaml(copy.deepcopy(snapshot["local"]))
    except Exception as exc:
        errors.append(f"persisted state restore failed: {str(exc)[:240]}")

    compose_path = snapshot["compose_path"]
    try:
        if snapshot["compose_exists"]:
            compose_path.parent.mkdir(parents=True, exist_ok=True)
            compose_path.write_bytes(snapshot["compose_bytes"] or b"")
        elif compose_path.exists():
            compose_path.unlink()
    except Exception as exc:
        errors.append(f"Compose artifact restore failed: {str(exc)[:240]}")

    # Before the web tier: the restored mounts need the links that match them.
    wiring = snapshot.get("wiring")
    if wiring is not None:
        errors.extend(_restore_wiring_links(wiring))

    unreachable_before = False
    runtime = snapshot.get("runtime") or {}
    old_server = runtime.get("server", "nginx")
    if runtime_touched and old_server != "herd":
        services = ["wp"]
        if old_server == "nginx":
            services.append("nginx")
        try:
            was_running = snapshot.get("runtime_running")
            if was_running is False:
                result = compose("stop", *services, instance=name, check=False,
                                 capture=True, timeout=30)
            else:
                result = compose("up", "-d", "--no-deps", "--force-recreate",
                                 *services, instance=name, check=False,
                                 capture=True)
            returncode = getattr(result, "returncode", 0)
            if returncode not in (None, 0):
                detail = (getattr(result, "stderr", "") or
                          getattr(result, "stdout", "") or
                          f"exit {returncode}").strip()
                errors.append(f"runtime rollback failed: {detail[:240]}")
            elif was_running is not False:
                reachable = not runtime.get("wordpress_port") or _wait_reachable(runtime)
                # `up -d` also exits 0 for a container that stops right after.
                states = _running_service_states(name)
                down = [f"{service} ({states.get(service, 'not running')})"
                        for service in services if states.get(service) != "running"] \
                    if states is not None else []
                if states is None:
                    errors.append("runtime rollback unconfirmed: the state of "
                                  f"{' and '.join(services)} could not be read")
                elif down:
                    errors.append("runtime rollback failed: web service(s) not running: "
                                  + ", ".join(down))
                elif not reachable and snapshot.get("site_reachable") is False:
                    unreachable_before = True
                elif not reachable:
                    errors.append("runtime rollback failed: restored web tier did not become reachable")
        except Exception as exc:
            errors.append(f"runtime rollback failed: {str(exc)[:240]}")

    if errors:
        return {"ok": False, "state": "rollback_incomplete", "errors": errors}
    return {
        "ok": True,
        "state": "rolled_back" if runtime_touched else "state_and_artifact_restored",
        "runtime_restored": bool(runtime_touched and old_server != "herd"),
        "site_unreachable_before": unreachable_before,
        "wiring_started": wiring is not None,
        "errors": [],
    }
def registry_all() -> dict:
    """Compatibility facade for the typed project registry."""
    import sandbox_core as sc
    return sc.registry_all()


def registry_find_instance(instance_name: str) -> dict | None:
    """Compatibility facade for reverse instance ownership lookup."""
    import sandbox_core as sc
    return sc.registry_find_instance(instance_name)


def registry_put(root, label="default", **fields) -> dict:
    """Compatibility facade for updating one typed registry record."""
    import sandbox_core as sc
    return sc.registry_put(root, label=label, **fields)


def mutate_creation_url(project_dir, *, label, creation_context,
                        expected_incarnation, instance_id, url):
    """Write/read one authorized public URL under the exact owner project lock."""
    from urllib.parse import urlsplit
    from sandbox.server_config.models import validate_creation_context, creation_digest, validate_url_mutation_result
    from sandbox.server_config.creation_requests import (
        now, lookup_creation_receipt, validate_resolved_context, CreationRequestError,
    )
    context = validate_creation_context(creation_context)
    if not isinstance(expected_incarnation, str) or not re.fullmatch(r'inc_[0-9a-f]{32}', expected_incarnation):
        raise CreationRequestError('instance_incarnation_required')
    if not isinstance(instance_id, str) or not re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,62}', instance_id):
        raise CreationRequestError('creation_context_invalid')
    if not isinstance(url, str) or len(url.encode()) > 2048 or any(ord(char) < 33 or ord(char) == 127 for char in url):
        raise CreationRequestError('public_url_invalid')
    parsed = urlsplit(url)
    if parsed.scheme not in {'http', 'https'} or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise CreationRequestError('public_url_invalid')
    sc = _core()
    pconf = sc.load_project_config(project_dir, label=label)
    context = validate_resolved_context(context, pconf, label=label,
        create_allowed=context['intent_fields']['create_allowed'])
    if pconf.get('kind', 'wordpress') != 'wordpress' or pconf.get('server') == 'herd' or (pconf.get('wordpressRuntime') or {}).get('mode', 'compose') != 'compose':
        raise CreationRequestError('unsupported_capability')
    root = pconf['root']
    result = {'operation_id': context['operation_id'], 'request_id': context['request_id'],
        'target_digest': context['intent_fields']['target_scope_digest'],
        'expected_incarnation': expected_incarnation, 'observed_incarnation': None,
        'before_observed_at': None, 'writes': {'home': 'not_applicable', 'siteurl': 'not_applicable'},
        'readback': {'home': None, 'siteurl': None}, 'finished_at': None,
        'result_code': 'remote_instance_url_incomplete'}
    with sc.project_lock(root):
        def verify():
            record = sc.registry_get(root, label=label)
            proof = lookup_creation_receipt(record, context, expected_incarnation)
            if not proof.get('ok'):
                raise CreationRequestError(proof['error']['code'])
            if proof['creation_receipt']['instance_id'] != instance_id:
                raise CreationRequestError('instance_incarnation_changed')
            if proof['creation_receipt']['completion'] != 'succeeded':
                raise CreationRequestError('creation_request_unknown')
            result['observed_incarnation'] = record['instance_incarnation_id']
            result['before_observed_at'] = result['before_observed_at'] or now()
        verify()
        record = sc.registry_get(root, label=label)
        retained = record.get('creation_url_results', [])
        if not isinstance(retained, list) or len(retained) > 40:
            raise CreationRequestError('creation_receipt_capacity')
        url_digest = creation_digest(url)
        for saved in retained:
            if not isinstance(saved, dict) or len(json.dumps(saved).encode()) > 4096:
                raise CreationRequestError('creation_request_unavailable')
            if saved.get('operation_id') != context['operation_id']:
                continue
            if (saved.get('request_id') != context['request_id'] or
                    saved.get('intent_digest') != context['intent_digest'] or
                    saved.get('expected_incarnation') != expected_incarnation or
                    saved.get('url_digest') != url_digest):
                raise CreationRequestError('creation_request_conflict')
            # Unknown pre-write reservation is a retained result too. Never
            # replay a write after response loss or a controller interruption.
            prior_result = validate_url_mutation_result(saved['result'])
            if any(prior_result[key] != result[key] for key in ('operation_id', 'request_id', 'expected_incarnation', 'target_digest')):
                raise CreationRequestError('creation_request_conflict')
            return prior_result
        if len(retained) >= 40:
            raise CreationRequestError('creation_receipt_capacity')
        reserved = {'operation_id': context['operation_id'], 'request_id': context['request_id'],
                    'intent_digest': context['intent_digest'],
                    'expected_incarnation': expected_incarnation, 'url_digest': url_digest,
                    'result': dict(result, writes={'home': 'unknown', 'siteurl': 'unknown'},
                                   finished_at=now())}
        retained = [*retained, reserved]
        sc.registry_put(root, label=label, creation_url_results=retained)
        try:
            for field in ('home', 'siteurl'):
                verify()
                result['writes'][field] = 'attempted'
                response = wpcli(['option', 'update', field, url], instance=instance_id,
                                 check=False, capture=True, timeout=20)
                result['writes'][field] = 'succeeded' if response.returncode == 0 else 'failed'
            for field in ('home', 'siteurl'):
                verify()
                response = wpcli(['option', 'get', field], instance=instance_id,
                                 check=False, capture=True, timeout=20)
                result['readback'][field] = response.returncode == 0 and (response.stdout or '').strip() == url
            if all(value == 'succeeded' for value in result['writes'].values()) and all(result['readback'].values()):
                result['result_code'] = 'remote_instance_url_verified'
        except (ValueError, RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
            if getattr(exc, 'code', str(exc)) == 'instance_incarnation_changed':
                result['result_code'] = 'instance_incarnation_changed'
            for field, value in result['writes'].items():
                if value == 'attempted':
                    result['writes'][field] = 'unknown'
        result['finished_at'] = now()
        # A failed final commit leaves the prior unknown result intact. It
        # cannot authorize another attempt; callers retain partial evidence.
        current = sc.registry_get(root, label=label)
        if (current or {}).get('instance_incarnation_id') != expected_incarnation:
            result['result_code'] = 'instance_incarnation_changed'
            return result
        result = validate_url_mutation_result(result)
        reserved = dict(reserved, result=result)
        sc.registry_put(root, label=label, creation_url_results=[*retained[:-1], reserved])
    return result
