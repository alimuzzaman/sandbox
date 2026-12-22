"""Server-side teardown of expired or merged temporary targets (spec 077, R3).

Runs on the host: inside the cleanup routine, through ``sb host stack reap --here``,
and, over SSH, from a controller's ``stack reap --remote`` or safe-tier cleanup.

Order for each target, every step re-runnable:

1. Under the store lock, re-read the record and re-check eligibility; mark it
   ``reaping`` (a later run resumes a ``reaping`` record).
2. List what the target owns (containers, volumes, networks, own and
   explicitly named image tags, the route file, certificates, runtime and
   source directories) and append one manifest intent line per item before
   anything is removed.
3. Remove the route (the nginx transaction, or the Caddy file plus a reload of
   a running Caddy), then the certificates, then the stack, runtime directory
   and, once no environment of the project remains, the source directory with
   ``host destroy``'s own guarded command.
4. Under the store lock, mark the record ``reaped``; then remove this host's own
   stack record and ``runtime/stacks/<slug>`` unless a follow still names it.

A ``reaped`` record is pruned once its teardown is ``REAPED_RETENTION_SECONDS``
old and it left no DNS behind (``hoststore.prunable``). Hosted, permanent,
unclassified and invalid targets are never touched.

A native target (``runtime_kind: "native"`` with a ``native_target`` block in the
record, docs/research/rexenv-runtime.md section 7) has no Compose project: step
3 removes its incarnation-bound route, ``sandbox-login@<target>.service``, its
Sandbox-owned RexEnv sites (on a ``site_id`` match) and its runtime directory
through ``host destroy``'s native path, never runs ``docker``, and leaves every
``upstream`` service alone.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import shlex
import subprocess
import time
from dataclasses import replace
from pathlib import Path
from typing import Callable

from sandbox.hosting.lifetime import hoststore as hs

APPLY_GRACE_SECONDS = 2 * 3600
TRIGGERS = ("scheduled_routine", "stack_reap", "safe_tier")
FRONT_DOORS = ("nginx", "caddy")
_ID = re.compile(r"^[A-Za-z0-9_.:-]+$")

Runner = Callable[[str, int], "subprocess.CompletedProcess[str]"]


def local_runner(command: str, timeout: int) -> subprocess.CompletedProcess:
    return subprocess.run(["sh", "-c", command], capture_output=True, text=True, check=False,
                          timeout=timeout, start_new_session=True)


def _lines(result) -> list[str]:
    return [line.strip() for line in (result.stdout or "").splitlines() if line.strip()]


# Long enough for one Docker message, which names a network and its 64-character id.
_REASON_CHARS = 400


def _error_detail(result) -> str:
    """The last line a failed step wrote on stderr, redacted, or nothing."""
    lines = [line.strip() for line in (result.stderr or "").splitlines() if line.strip()]
    if not lines:
        return ""
    from sandbox.core._remote import redact_text
    return ": " + redact_text(lines[-1])[:300]


def _keep_error(store: hs.Store, key: str, reason: str) -> None:
    """Put a failed teardown's reason on its record, so ``stack down`` can say why it still waits."""
    try:
        with store.lock():
            record = store.load()[0].get(key)
            if record is not None and record.state == "reaping":
                store.write(replace(record, extra={**record.extra, hs.REAP_ERROR: reason}))
    except (OSError, hs.StoreRefusal):
        pass  # the manifest and the outcome already have it


class Manifest:
    """Append-only deletion manifest, same record shape as the resources probe."""

    def __init__(self, home: Path, run_id: str, trigger: str):
        directory = Path(home) / "runtime" / "resources" / "deletions"
        directory.mkdir(parents=True, exist_ok=True)
        os.chmod(directory, 0o700)
        self.path = directory / f"hosted-{run_id}.jsonl"
        self.run_id, self.trigger, self.seq = run_id, trigger, 0

    def append(self, record: dict) -> None:
        self.seq += 1
        line = {"schema": 1, "run_id": self.run_id, "seq": self.seq, "trigger": self.trigger,
                "at": hs.to_rfc3339(time.time()), **record}
        descriptor = os.open(str(self.path), os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600)
        try:
            os.write(descriptor, (json.dumps(line, sort_keys=True, separators=(",", ":")) + "\n").encode())
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def _candidates(store: hs.Store, now: int, front_doors=FRONT_DOORS) -> tuple[list[dict], list[dict]]:
    """(eligible targets, skipped targets with reasons); reads only."""
    records, invalid = store.load()
    eligible, skipped = [], []
    for key in sorted(records):
        record = records[key]
        verdict = hs.eligibility(record, now)
        if not verdict.eligible:
            continue
        row = {"compose_project": key, "reason": verdict.reason, "state": record.state,
               "slug": record.stack.slug if record.stack else None,
               "owner": record.owner.label, "expires_at": record.expires_at}
        if "baseline_binding" in record.extra:
            skipped.append({**row, "status": "skipped", "reason": "baseline_lifecycle_unavailable"})
            continue
        if record.front_door not in front_doors:
            skipped.append({**row, "status": "skipped", "reason": "front_door_capability_unavailable"})
            continue
        updated = hs.parse_rfc3339(record.updated_at) or 0
        if record.state == "active" and now - updated < APPLY_GRACE_SECONDS:
            skipped.append({**row, "status": "skipped", "reason": "recently_applied"})
            continue
        eligible.append(row)
    for key in sorted(invalid):
        skipped.append({"compose_project": key, "status": "skipped", "reason": "record_invalid"})
    return eligible, skipped


def plan(home: Path, now: int) -> dict:
    eligible, skipped = _candidates(hs.Store(home), now)
    return {"candidates": eligible, "skipped": skipped}


def _inventory(name: str, paths: dict, route: str, certs: list[str], runner: Runner) -> dict:
    from sandbox.hosting import destroy
    label = shlex.quote(f"label=com.docker.compose.project={name}")
    own = shlex.quote(f"^{re.escape(name)}-[^:]*:")
    command = (
        "set -u; if [ \"$(id -u)\" = 0 ]; then SUDO=; else SUDO=sudo; fi; "
        "docker info >/dev/null 2>&1 || exit 3; "
        # A failed listing must fail the inventory, never read as empty.
        f"c=$(docker ps -aq --filter {label}) || exit 3; "
        f"v=$(docker volume ls -q --filter {label}) || exit 3; "
        f"n=$(docker network ls -q --filter {label}) || exit 3; "
        f"t=$(docker images --format '{{{{.Repository}}}}:{{{{.Tag}}}}' --filter {label}) || exit 3; "
        "printf '%s\\n' \"$c\" | sed '/^$/d; s/^/container=/'; "
        "printf '%s\\n' \"$v\" | sed '/^$/d; s/^/volume=/'; "
        "printf '%s\\n' \"$n\" | sed '/^$/d; s/^/network=/'; "
        f"printf '%s\\n' \"$t\" | sort -u | grep -E {own} | sed 's/^/image=/'; "
        f"printf '%s\\n' \"$t\" | sort -u | grep -Ev {own} | grep -Fxv '<none>:<none>' "
        f"| grep -E {destroy._SAFE_REF} | sed 's/^/named_image=/'; "
        # Recorded tags may carry another project's label (decision 0009); list them too.
        f"{destroy._recorded_probe_shell(paths, own)}"
        f"if $SUDO test -f {shlex.quote(route)}; then echo route={shlex.quote(route)}; fi; "
        + "".join(f"if $SUDO test -e {shlex.quote(path)}; then echo cert={shlex.quote(path)}; fi; "
                  for path in certs)
        + f"if [ -e {shlex.quote(paths['runtime'])} ]; then echo runtime={shlex.quote(paths['runtime'])}; fi; "
        "echo done=1")
    result = runner(command, 120)
    found: dict = {"container": [], "volume": [], "network": [], "image": [], "named_image": [],
                   "route": [], "cert": [], "runtime": []}
    lines = _lines(result)
    if result.returncode != 0 or "done=1" not in lines:
        raise RuntimeError(f"inventory failed (exit {result.returncode})")
    for line in lines:
        kind, _sep, value = line.partition("=")
        if kind == "recorded_image":
            kind = "named_image"
        if kind in found and value and value not in found[kind]:
            found[kind].append(value)
    return found


def _source_removable(home: Path, record: hs.TargetRecord, records: dict, invalid=()) -> bool:
    """Only when no other environment of the project remains, on disk or in a record.

    Checked before the teardown, so this target's own runtime directory may
    still exist; the teardown's shell checks again, after removing it, under the
    source lock (``host destroy``'s guards: lock, mounts, leases, containers).
    """
    project_runtime = home / "runtime" / "hosts" / record.project
    try:
        others = [child for child in project_runtime.iterdir() if child.name != record.environment]
    except FileNotFoundError:
        others = []
    except OSError:
        return False
    if others:
        return False
    prefix = f"sandbox-host-{record.project}-"
    if any(str(key).startswith(prefix) for key in invalid):
        return False
    return not any(other.project == record.project and other.compose_project != record.compose_project
                   and other.state != "reaped" for other in records.values())


def _route_command(name: str, front_door: str, route: str) -> str:
    from sandbox.hosting import destroy
    if front_door == "caddy":
        return destroy.caddy_route_cleanup_command(name)
    from sandbox.hosting.front_door import nginx as nginx_edge
    return nginx_edge.transaction_command(route, None, "absent", operation="reap", remove=True)


def _host_local(home: Path) -> bool:
    """Whether this process's runtime directory is ``home``'s (never in a test home)."""
    from sandbox.hosting import stack_registry
    try:
        return stack_registry.stacks_dir().resolve().parent == (Path(home) / "runtime").resolve()
    except OSError:
        return False


def _followed(remote: str | None, slug: str | None) -> bool:
    """Whether a follow on this host names the stack; unreadable counts as yes."""
    from sandbox.hosting.follow.store import FollowStore
    store = FollowStore()
    try:
        for name in store.names():
            follow = store.read(name)
            if follow and follow.get("name") == slug and (remote is None or follow.get("remote") == remote):
                return True
    except Exception:  # noqa: BLE001 -- an unreadable follow keeps the stack record
        return True
    return False


def _remote_is_this_host(remote: object) -> bool | None:
    """Whether a stack record's remote name can be this host; None when unknown.

    A name this host registers as one of its own remotes is another machine
    (as for ``login-url --here``): its record belongs to a copy there.
    """
    if not isinstance(remote, str) or not remote:
        return False
    import sandbox.core._remote as remote_registry
    try:
        own = remote_registry.get_remote(remote, adopt_joined=False)
    except Exception:  # noqa: BLE001 -- fail closed: an unreadable registry keeps the record
        return None
    return own is None


def _host_stack_cleanup(home: Path, record: hs.TargetRecord, manifest: Manifest) -> list[dict]:
    """Remove this host's own stack record and ``runtime/stacks/<slug>`` for the target.

    Only when the stack registry is under ``home`` (the reaper's own host), and
    never for a stack a follow names: its next poll must still see the record
    to pause as ``stack_reaped`` (spec 089). The reaped record must name a
    stack copy, and only the one local record of that copy (same project,
    environment, slug and copy id, whatever remote name it was made through)
    is forgotten; a record of the same stack on another remote is another
    copy and stays, and more than one match keeps them all. A match made
    through a remote name this host itself registers (another machine), or
    one whose remote cannot be checked, is kept too. A slug directory
    another record still uses stays too (:func:`host_stack.forget_stack`).
    """
    if not _host_local(home) or record.stack is None or not record.stack.copy_id:
        return []
    from sandbox.commands import host_stack
    from sandbox.hosting import stack_registry
    rows = []
    try:
        with stack_registry.locked(timeout_seconds=30) as registry:
            matches = [item for item in registry.data["stacks"].values() if isinstance(item, dict)
                       and item.get("project") == record.project
                       and item.get("environment") == record.environment
                       and item.get("slug") == record.slug
                       and item.get("copy_id") == record.stack.copy_id]
            if len(matches) > 1:
                return [{"slug": item.get("slug"), "remote": item.get("remote"), "status": "kept",
                         "reason": "ambiguous_copy"} for item in matches]
            for item in list(matches):
                local = _remote_is_this_host(item.get("remote"))
                if local is not True:
                    rows.append({"slug": item.get("slug"), "remote": item.get("remote"), "status": "kept",
                                 "reason": "other_remote" if local is False else "remote_unverified"})
                    matches.remove(item)
            for item in matches:
                slug, remote = item.get("slug"), item.get("remote")
                if _followed(remote, slug):
                    rows.append({"slug": slug, "status": "kept", "reason": "followed"})
                    continue
                manifest.append({"phase": "intent", "kind": "stack_dir",
                                 "path": str(stack_registry.stack_dir(slug)),
                                 "compose_project": record.compose_project})
                forgotten = host_stack.forget_stack(registry, item, guarded=True)
                rows.append({"slug": slug, "status": "removed", **forgotten})
    except (TimeoutError, OSError, RuntimeError, stack_registry.StackRegistryError) as exc:
        rows.append({"status": "kept", "reason": type(exc).__name__})
    return rows


def _prunable(store: hs.Store, now: int, home: Path) -> list[str]:
    records, _invalid = store.load()
    keys = [key for key, record in sorted(records.items()) if hs.prunable(record, now)]
    if keys and _host_local(home):
        from sandbox.hosting import stack_registry
        try:
            stacks = [item for item in stack_registry.read()["stacks"].values() if isinstance(item, dict)]
        except stack_registry.StackRegistryError:
            return []
        # A stack record that outlived its reap (a follow names it) keeps the
        # reaped record, so the follow still reads ``stack_reaped``.
        held = {hs.compose_project_for(item.get("project"), item.get("environment")) for item in stacks
                if isinstance(item.get("project"), str) and isinstance(item.get("environment"), str)}
        keys = [key for key in keys if key not in held]
    return keys


def _prune(store: hs.Store, manifest: Manifest, now: int, keys: list[str], run_id: str) -> list[str]:
    pruned = []
    for key in keys:
        with store.lock():
            records, _invalid = store.load()
            record = records.get(key)
            if record is None or not hs.prunable(record, now):
                continue
            manifest.append({"phase": "intent", "kind": "lifetime_record", "path": key,
                             "compose_project": key, "reason": "reaped_retention"})
            deleted = store.delete(key)
            if deleted:
                store.audit("pruned", key, None, now, run_id=run_id,
                            reaped_at=record.reap_run.finished_at)
                pruned.append(key)
            manifest.append({"phase": "outcome", "kind": "lifetime_record", "path": key,
                             "status": "removed" if deleted else "already_absent"})
    return pruned


def _native_target(record: hs.TargetRecord):
    """The native target a lifetime record carries (``runtime_kind: "native"``), or None.

    Both fields live in the record's ``extra``; a Compose record has neither.
    """
    from sandbox.hosting import destroy
    try:
        return destroy.native_target(record.extra, record.project, record.environment)
    except destroy.DestroyError as exc:
        raise RuntimeError(exc.code) from None


def _native_teardown(home: Path, record: hs.TargetRecord, native, manifest: Manifest,
                     runner: Runner) -> dict:
    """Reap a native target: route, login unit, owned sites, runtime dir; never ``docker``.

    ``upstream`` services belong to someone else and are only reported.
    """
    from sandbox.hosting import destroy
    from sandbox.hosting.front_door import nginx as nginx_edge
    from sandbox.hosting.native.models import KIND_REXENV_SITE
    name = record.compose_project
    if native.routes and record.front_door != "nginx":
        raise RuntimeError("front_door_capability_unavailable")
    paths = destroy._paths(str(home), record.project, record.environment)
    route = nginx_edge.instance_route_file(native.incarnation_id) if native.routes else None
    reason = record.reap_run.reason if record.reap_run else None
    sites = native.services_of(KIND_REXENV_SITE)
    intents = ([("route", route)] if route else []) \
        + ([("login_unit", native.login_unit)] if native.login_unit else []) \
        + [("rexenv_site", f"{service.native_name}#{service.site_id}") for service in sites] \
        + [("wp_dir", service.wp_dir) for service in sites] \
        + ([("runtime", paths["runtime"])] if Path(paths["runtime"]).exists() else [])
    for kind, item in intents:
        manifest.append({"phase": "intent", "kind": kind, "path": item, "compose_project": name,
                         "incarnation_id": native.incarnation_id, "reason": reason})

    def run(command: str, timeout: int, input=None):
        if input is not None:
            raise RuntimeError("the reaper never writes through stdin")
        return runner(command, timeout)

    def remove_route(_record):
        result = runner(nginx_edge.transaction_command(route, None, "absent", operation="reap", remove=True),
                        nginx_edge.TRANSACTION_TIMEOUT_SECONDS + 30)
        if result.returncode != 0:
            raise RuntimeError(f"route removal failed (exit {result.returncode})")
        return {"state": "removed", "file": route}

    try:
        outcome = destroy.execute_native_destroy(native, run=run, front_door=record.front_door,
                                                 paths=paths, route_remover=remove_route)
    except destroy.DestroyError as exc:
        raise RuntimeError(f"native teardown incomplete ({exc.code})") from None
    removed = {kind: sum(1 for item_kind, _item in intents if item_kind == kind)
               for kind in ("route", "login_unit", "rexenv_site", "wp_dir", "runtime")}
    return {"removed": removed, "source_removed": False, "source": "kept:native",
            "named_images": {"removed": [], "kept": []}, "runtime_kind": "native",
            "upstream_preserved": outcome.get("upstream_preserved", [])}


def _teardown(home: Path, record: hs.TargetRecord, store: hs.Store, manifest: Manifest,
              runner: Runner) -> dict:
    # A legacy deletion path cannot substitute for the original live gate
    # actor, tracked cessation and canonical writer admission. No bypass flag.
    if "baseline_binding" in record.extra:
        raise RuntimeError("baseline_lifecycle_unavailable")
    from sandbox.hosting import destroy
    from sandbox.hosting.front_door import nginx as nginx_edge
    name = record.compose_project
    if name != destroy.compose_name(record.project, record.environment):
        raise RuntimeError("record identity does not match its compose project")
    native = _native_target(record)
    if native is not None:
        return _native_teardown(home, record, native, manifest, runner)
    front_door = record.front_door
    paths = destroy._paths(str(home), record.project, record.environment)
    route = destroy._route_file(name, front_door)
    certs = destroy._cert_dirs(name, front_door)
    found = _inventory(name, paths, route, certs, runner)
    with store.lock():
        records, invalid = store.load()
    source = Path(paths["source"])
    remove_source = (source.is_dir() and not source.is_symlink()
                     and _source_removable(home, record, records, invalid))
    for kind in ("route", "cert", "container", "volume", "network", "image", "named_image", "runtime"):
        for item in found[kind]:
            manifest.append({"phase": "intent", "kind": kind, "path": item, "compose_project": name,
                             "reason": record.reap_run.reason if record.reap_run else None})
    if remove_source:
        manifest.append({"phase": "intent", "kind": "source", "path": str(source), "compose_project": name})
    # Steps run in order; each is safe to repeat after an interruption. A Caddy
    # route is always cleaned: the reload also covers a file an earlier run removed.
    if found["route"] or front_door == "caddy":
        timeout = (nginx_edge.TRANSACTION_TIMEOUT_SECONDS + 30 if front_door == "nginx"
                   else destroy.CADDY_LOCK_WAIT_SECONDS + 4 * destroy.CADDY_PHASE_TIMEOUT_SECONDS + 30)
        result = runner(_route_command(name, front_door, route), timeout)
        if result.returncode != 0:
            raise RuntimeError(f"route removal failed (exit {result.returncode})")
    result = runner(destroy.edge_cleanup_command(name, front_door), 120)
    if result.returncode != 0:
        raise RuntimeError(f"certificate removal failed (exit {result.returncode})")
    result = runner(destroy._remote_teardown_command(name, paths, remove_source=remove_source), 900)
    lines = _lines(result)
    if result.returncode != 0 or "removed" not in lines:
        raise RuntimeError(f"stack teardown incomplete (exit {result.returncode})" + _error_detail(result))
    source_state = next((line[len("source="):] for line in lines if line.startswith("source=")),
                        "kept:not_planned")
    removed = {kind: len(items) for kind, items in found.items()}
    return {"removed": removed, "source_removed": source_state == "removed", "source": source_state,
            "named_images": destroy.parse_named_images(lines)}


def reap(home: Path, *, now: int | None = None, run_id: str | None = None, trigger: str = "stack_reap",
         confirm: bool, runner: Runner | None = None, budget_seconds: float = 1500,
         allow_caddy: bool = False,
         monotonic: Callable[[], float] = time.monotonic) -> dict:
    """Plan or run one reap pass on this host. Never raises for a single target."""
    home = Path(home)
    runner = runner or local_runner
    now = int(time.time()) if now is None else now
    run_id = run_id or secrets.token_hex(16)
    if not _ID.match(run_id) or trigger not in TRIGGERS:
        raise ValueError("invalid run id or trigger")
    store = hs.Store(home)
    front_doors = FRONT_DOORS if trigger == "stack_reap" or allow_caddy else ("nginx",)
    forget_local = trigger == "stack_reap" or allow_caddy
    eligible, skipped = _candidates(store, now, front_doors)
    prunable = _prunable(store, now, home) if forget_local else []
    result = {"ok": True, "action": "stack-reap", "mode": "confirm" if confirm else "plan",
              "run_id": run_id, "candidates": eligible, "skipped": skipped, "outcomes": [],
              "prunable": prunable}
    if not confirm or not (eligible or prunable):
        return result
    manifest = Manifest(home, run_id, trigger)
    manifest.append({"phase": "run_start", "candidates": len(eligible), "prunable": len(prunable)})
    result["manifest"] = str(manifest.path)
    started = monotonic()
    caller = None
    for row in eligible:
        key = row["compose_project"]
        if monotonic() - started > budget_seconds:
            result["outcomes"].append({"compose_project": key, "status": "skipped", "reason": "budget_exhausted"})
            continue
        with store.lock():
            records, _invalid = store.load()
            record = records.get(key)
            verdict = hs.eligibility(record, now) if record is not None else None
            if record is not None and "baseline_binding" in record.extra:
                result["outcomes"].append({"compose_project": key, "status": "skipped",
                                           "reason": "baseline_lifecycle_unavailable"})
                continue
            if record is None or not verdict.eligible or record.front_door not in front_doors:
                result["outcomes"].append({"compose_project": key, "status": "skipped",
                                           "reason": "changed_since_plan"})
                manifest.append({"phase": "outcome", "path": key, "status": "skipped",
                                 "reason": "changed_since_plan"})
                continue
            if record.state == "active":
                record = replace(record, state="reaping", updated_at=hs.to_rfc3339(now),
                                 reap_run=hs.ReapInfo(run_id, hs.to_rfc3339(now), verdict.reason))
                store.write(record)
                store.audit("reaping", key, caller, now, run_id=run_id, reason=verdict.reason)
        try:
            removed = _teardown(home, record, store, manifest, runner)
            removed["host_stacks"] = _host_stack_cleanup(home, record, manifest) if forget_local else []
            if any(row.get("status") == "kept" and row.get("reason") not in {
                    "ambiguous_copy", "other_remote", "remote_unverified", "followed"}
                   for row in removed["host_stacks"]):
                raise RuntimeError("local stack cleanup incomplete")
        except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
            reason = str(exc)[:_REASON_CHARS]
            result["outcomes"].append({"compose_project": key, "status": "failed", "reason": reason})
            manifest.append({"phase": "outcome", "path": key, "status": "failed", "reason": reason})
            result["ok"] = False
            _keep_error(store, key, reason)
            continue
        with store.lock():
            records, _invalid = store.load()
            current = records.get(key) or record
            extra = {name: value for name, value in current.extra.items() if name != hs.REAP_ERROR}
            finished = replace(current, state="reaped", extra=extra, updated_at=hs.to_rfc3339(now), reap_run=replace(
                current.reap_run or record.reap_run, finished_at=hs.to_rfc3339(time.time()),
                dns_left=current.dns_mode != "wildcard"))
            store.write(finished)
            store.audit("reaped", key, caller, now, run_id=run_id)
        manifest.append({"phase": "outcome", "path": key, "status": "removed", **removed})
        result["outcomes"].append({"compose_project": key, "status": "reaped", "reason": verdict.reason,
                                   **removed})
    if prunable:
        result["pruned"] = _prune(store, manifest, now, prunable, run_id)
    return result


def host_home() -> Path:
    from sandbox.resources.host_guard import host_runtime
    return host_runtime().parent


def run_here(*, confirm: bool, trigger: str = "stack_reap", run_id: str | None = None,
             budget_seconds: float = 1500) -> dict:
    """``sb host stack reap --here``: hold the reclaim guard, skip a busy host."""
    from sandbox.resources.host_guard import apply_transaction_active, try_reclaim_guard
    home = host_home()
    if not confirm:
        return reap(home, confirm=False, trigger=trigger, run_id=run_id)
    if apply_transaction_active():
        return {"ok": True, "action": "stack-reap", "mode": "confirm", "status": "skipped_busy",
                "reason": "apply_transaction_active", "candidates": [], "outcomes": []}
    with try_reclaim_guard(runtime=home / "runtime", holder="stack_reaper") as acquired:
        if not acquired:
            return {"ok": True, "action": "stack-reap", "mode": "confirm", "status": "skipped_busy",
                    "reason": "host_reclaim_busy", "candidates": [], "outcomes": []}
        return reap(home, confirm=True, trigger=trigger, run_id=run_id, budget_seconds=budget_seconds)


REAP_UNAVAILABLE = "stack_reap_unavailable"


def run_remote(entry: dict, remote_name: str, *, confirm: bool, trigger: str = "stack_reap") -> dict:
    """Run the pass on ``entry`` through its installed Sandbox runtime."""
    import sandbox.core._remote as remote
    from sandbox.core._hosting import HostingRefusal
    sb = remote.remote_sb_path(entry)
    argv = [sb, "host", "stack", "reap", "--here", "--confirm" if confirm else "--plan",
            "--trigger", trigger, "--json"]
    result = remote.ssh_run(entry, shlex.join(argv), timeout=1800)
    lines = [line for line in (result.stdout or "").splitlines() if line.strip().startswith("{")]
    try:
        payload = json.loads(lines[-1]) if lines else None
    except json.JSONDecodeError:
        payload = None
    if not isinstance(payload, dict):
        detail = remote.redact_text((result.stderr or result.stdout or "").strip())[-300:]
        if "invalid choice" in detail or "unrecognized arguments" in detail:
            raise HostingRefusal(REAP_UNAVAILABLE, "the remote runtime has no stack reap yet; migrate it "
                                 "(sb remote service migrate) first")
        raise HostingRefusal(REAP_UNAVAILABLE, f"stack reap on the remote gave no result "
                             f"(exit {result.returncode}): {detail}")
    if not payload.get("ok") and payload.get("code"):
        raise HostingRefusal(str(payload["code"]), str(payload.get("error") or "refused"))
    payload["remote"] = remote_name
    return payload
