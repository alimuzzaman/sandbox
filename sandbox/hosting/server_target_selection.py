"""Read an existing owner's deployed exec selector without controller history.

The target's lifetime record (which must be active: no destroy or reap) and the
running containers found by their Compose labels select it. Apply history (the
summary's status, the checkout HEAD, compose files' Git state, recovery fences)
is not read as a condition. Nothing here adopts, claims, repairs or deploys a
target.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
from pathlib import Path
import re
import shlex
import time

from sandbox.hosting.target_resolution import ResolvedTarget, TargetRefusal, parse_target

UNAVAILABLE = "host_server_target_evidence_unavailable"
BUSY = "host_target_busy"
_ISSUER = object()


# Closed, bounded cause of a refusal, carried beside the stable outer ``code``.
# Every value names one class of refusal branch below; none carries a value read
# from the server. Old controllers ignore it and keep handling ``code``.
REASONS = frozenset({
    "store_truncated", "lifetime_record_missing", "lifetime_record_ambiguous",
    "lifetime_record_mismatch", "lifetime_record_invalid", "lifetime_not_active",
    "summary_missing", "summary_ambiguous", "summary_lifetime_mismatch", "last_apply_not_succeeded",
    "recovery_repo_unreadable", "recovery_record_invalid", "recovery_operation_active",
    "source_checkout_missing", "source_checkout_unreadable", "source_revision_mismatch",
    "containers_missing", "containers_unsettled", "container_inspect_failed",
    "container_label_mismatch", "container_duplicate_service",
    "compose_files_mismatch", "compose_override_missing", "compose_file_outside_source",
    "compose_file_missing", "compose_file_uncommitted", "compose_file_drift",
    "probe_failed", "observation_interrupted", "selection_changed", "selector_changed",
    "evidence_invalid"})
# Older servers still send these; this one no longer refuses on apply history
# (summary status, checkout HEAD, compose files' Git state, recovery fences).
# They stay in REASONS so a controller renders an older server's refusal.
RETIRED_REASONS = frozenset({
    "summary_ambiguous", "summary_lifetime_mismatch", "last_apply_not_succeeded",
    "recovery_repo_unreadable", "recovery_record_invalid", "recovery_operation_active",
    "source_checkout_unreadable", "source_revision_mismatch",
    "compose_files_mismatch", "compose_override_missing", "compose_file_outside_source",
    "compose_file_missing", "compose_file_uncommitted", "compose_file_drift"})
# Only these may name a file, and only by its path inside the deployed project.
LOCATOR_REASONS = frozenset({"compose_file_missing", "compose_file_uncommitted", "compose_file_drift"})
_LOCATOR = re.compile(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+){0,15}")


def safe_locator(value):
    """A project-relative POSIX path, or None. Never absolute, ``..``, or control text."""
    if (not isinstance(value, str) or not 0 < len(value) <= 255
            or _LOCATOR.fullmatch(value) is None
            or any(part in (".", "..") for part in value.split("/"))):
        return None
    return value


def target_reason(reason, locator=None):
    """``(reason, locator)`` when both are inside the closed contract, else what survives."""
    if not isinstance(reason, str) or reason not in REASONS:
        return None, None
    return reason, (safe_locator(locator) if reason in LOCATOR_REASONS else None)


def _refuse(code=UNAVAILABLE, reason="evidence_invalid", locator=None):
    refusal = TargetRefusal(code, "server target evidence is missing, changed or uncertain")
    refusal.reason, refusal.locator = target_reason(reason, locator)
    if refusal.reason is None:
        refusal.reason = "evidence_invalid"
    raise refusal


@dataclass(frozen=True)
class OwnerExecSelection:
    target: ResolvedTarget
    copy_id: str | None
    source_commit: str
    source_origin_commit: str
    source_dir: str
    compose_files: tuple[str, ...]
    native_keys: tuple[str, ...]
    services: tuple[tuple[str, int, str], ...]
    # ``services`` with the whole 64-character IDs, for ``docker exec`` only.
    containers: tuple[tuple[str, int, str], ...]
    fingerprint: str
    _entry: object = field(repr=False, compare=False)
    _seal: object = field(repr=False, compare=False)
    expected_selector_digest: str | None = field(default=None, repr=False)

    def require_current(self):
        if type(self) is not OwnerExecSelection or self._seal is not _ISSUER:
            _refuse(reason="evidence_invalid")
        current = read_owner_exec_selection(self._entry,
            target=self.target.label, name=None, environment=self.target.environment,
            expected_selector_digest=self.expected_selector_digest)
        if current != self:
            _refuse(reason="selection_changed")
        return self

    def exec_prefix(self, service):
        self.require_current()
        # Docker takes an exact container name before an ID prefix, so only the
        # whole ID is sure to name the container that was inspected.
        matches = [identifier for name, index, identifier in self.containers
                   if name == service and index == 1]
        if len(matches) != 1:
            raise TargetRefusal("host_exec_unknown_service", "selected service has no unique running first container")
        return shlex.join(["docker", "exec", "-i", matches[0]])


def _output(run, argv, reason="probe_failed", locator=None):
    result = run(argv)
    if result.returncode or result.stderr or len(result.stdout or "") > 65536:
        _refuse(reason=reason, locator=locator)
    return (result.stdout or "").strip()


_GONE = re.compile(r"(?i)(?:error: no such object|error response from daemon: no such container): ([0-9a-f]{12,64})")
_FULL_ID = re.compile(r"[0-9a-f]{64}")
_SCANS = 8


def _vanished(result, ids):
    """Only Docker's own not-found reply for ids it was asked about counts.

    Any other failure, output or id refuses: that is not a removed container.
    """
    lines = [line.strip() for line in (result.stderr or "").splitlines() if line.strip()]
    matches = [_GONE.fullmatch(line) for line in lines]
    return bool(result.returncode) and bool(lines) and all(
        match is not None and match[1] in ids for match in matches)


_COMPOSE_PROJECTION_LABELS = (
    "com.docker.compose.project",
    "com.docker.compose.project.config_files",
    "com.docker.compose.project.working_dir",
    "com.docker.compose.service",
    "com.docker.compose.container-number",
)


def _compose_containers_socket(socket_path: str, owner_uid: int, compose_project: str, *,
                               check, timeout: float = 10, deadline: float | None = None):
    from sandbox.hosting import docker_engine_read

    def call_timeout() -> float:
        if deadline is None:
            return timeout
        return max(0.001, min(float(timeout), deadline - time.monotonic()))

    for _ in range(_SCANS):
        check()
        try:
            ids = docker_engine_read.list_project_containers(
                socket_path, owner_uid, compose_project, timeout=call_timeout())
        except docker_engine_read.DockerSocketError:
            _refuse(reason="container_inspect_failed")
        if not ids:
            _refuse(reason="containers_missing")
        if len(ids) > 64 or any(_FULL_ID.fullmatch(item) is None for item in ids):
            _refuse(reason="container_inspect_failed")
        try:
            records = docker_engine_read.inspect_containers(
                socket_path, owner_uid, ids, timeout=call_timeout())
        except docker_engine_read.ContainerNotFoundError:
            continue
        except docker_engine_read.DockerSocketError:
            _refuse(reason="container_inspect_failed")
        lines = [
            json.dumps([record["labels"].get(key) for key in _COMPOSE_PROJECTION_LABELS])
            for record in records
        ]
        try:
            relisted = docker_engine_read.list_project_containers(
                socket_path, owner_uid, compose_project, timeout=call_timeout())
        except docker_engine_read.DockerSocketError:
            _refuse(reason="container_inspect_failed")
        if sorted(relisted) != sorted(ids):
            continue
        check()
        return ids, lines
    _refuse(reason="containers_unsettled")


def _compose_containers(run, compose_project, projection):
    """List, inspect and re-list the project's running containers.

    A container removed between list and inspect (a plain `docker run --rm` of a
    Compose-built image carries the project label) restarts the scan from a
    fresh list, as does any change between list and re-list. Facts come only
    from one scan whose inspect succeeded and whose re-list matched; churn that
    never settles within _SCANS refuses.
    """
    listing = ["docker", "ps", "--filter", "label=com.docker.compose.project=" + compose_project,
               "--no-trunc", "--format", "{{.ID}}"]
    for _ in range(_SCANS):
        ids = _output(run, listing, reason="container_inspect_failed").splitlines()
        if not ids:
            _refuse(reason="containers_missing")
        if len(ids) > 64 or any(_FULL_ID.fullmatch(item) is None for item in ids):
            _refuse(reason="container_inspect_failed")
        result = run(["docker", "inspect", "--format", projection, *ids])
        if result.returncode or result.stderr:
            if _vanished(result, ids):
                continue
            _refuse(reason="container_inspect_failed")
        if len(result.stdout or "") > 65536:
            _refuse(reason="container_inspect_failed")
        lines = (result.stdout or "").strip().splitlines()
        if sorted(_output(run, listing, reason="container_inspect_failed").splitlines()) != sorted(ids):
            continue
        return ids, lines
    _refuse(reason="containers_unsettled")


def read_owner_exec_selection(entry, *, target=None, name=None, environment=None,
                              expected_selector_digest=None):
    from sandbox.hosting.server_cli_target import require_owner_target
    from sandbox.application.server_cli import owner_environment
    from sandbox.hosting import docker_engine_read
    context = require_owner_target(entry)
    if expected_selector_digest is not None and (not isinstance(expected_selector_digest, str)
            or re.fullmatch(r"sha256:[0-9a-f]{64}", expected_selector_digest) is None):
        raise TargetRefusal("host_target_invalid", "expected server selector digest is invalid")
    # One exec job reads this evidence eight times. The engine socket answers it
    # without starting three docker commands each time, as the inspect path does.
    sock = docker_engine_read.resolve_owner_socket(context.owner, owner_environment(context.owner))
    snapshot = _read_exec_snapshot(context.owner, entry.remote_name,
        target=target, name=name, environment=environment,
        run=lambda argv: entry.process(shlex.join(argv), timeout=30), check=entry.require_current,
        docker_socket=(sock, context.owner.uid) if sock is not None else None)
    entry.require_current()
    if expected_selector_digest is not None and expected_selector_digest != "sha256:" + snapshot["fingerprint"]:
        _refuse("host_server_target_changed", reason="selector_changed")
    return OwnerExecSelection(**snapshot, _entry=entry, _seal=_ISSUER,
        expected_selector_digest=expected_selector_digest)


def inspect_server_exec_target(*, origin_remote_name, target=None, name=None, environment=None):
    """Installed owner metadata reader; never an operation or process grant.

    The transport must authenticate its caller separately. A subsequent fixed
    server job must resolve again under its genuine retained process authority;
    returning this dictionary through a controller cannot issue that authority.
    """
    from sandbox.application import server_cli
    from sandbox.services.process import BoundedProcessRunner
    reader = getattr(server_cli, "read_current_server_owner", None)
    if reader is None:
        raise server_cli.ServerCLIUnavailable("installed owner metadata reader is unavailable")
    if not isinstance(origin_remote_name, str) or re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", origin_remote_name) is None:
        raise TargetRefusal("host_target_invalid", "original execution alias is invalid")
    owner = reader()
    if type(owner) is not server_cli.ServerCliOwner:
        raise server_cli.ServerCLIUnavailable("current installed owner metadata is unavailable")
    deadline = time.monotonic() + 30

    def check():
        if time.monotonic() >= deadline or reader() != owner:
            _refuse(reason="observation_interrupted")

    def run(argv):
        check()
        # All argv originate in the closed reader below, never in the request.
        # No shell, provider environment or full container inspect is used.
        env = {**server_cli.owner_environment(owner), "GIT_OPTIONAL_LOCKS": "0",
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_NO_LAZY_FETCH": "1", "GIT_NO_REPLACE_OBJECTS": "1"}
        # Parsed in memory and never shown; redaction would strip NUL and
        # rewrite paths before they are compared.
        result = BoundedProcessRunner(max_output=65536, terminate_on_output_limit=True,
                                      redact=False).run(
            tuple(argv), cwd=owner.home, env=env, timeout=max(0.001, deadline - time.monotonic()))
        check()
        if result.termination_reason is not None or result.stdout_truncated or result.stderr_truncated:
            _refuse(reason="probe_failed")
        return result

    from sandbox.hosting import docker_engine_read
    env = server_cli.owner_environment(owner)
    sock = docker_engine_read.resolve_owner_socket(owner, env)
    snapshot = _read_exec_snapshot(owner, origin_remote_name,
        target=target, name=name, environment=environment, run=run, check=check,
        docker_socket=(sock, owner.uid) if sock is not None else None,
        deadline=deadline)
    resolved = snapshot["target"]
    return {"schema_version": 1, "target_identity": owner.target_identity,
        "ownership_marker": owner.ownership_marker, "runtime_revision": owner.runtime_revision,
        "origin_remote_name": origin_remote_name, "project": resolved.project,
        "environment": resolved.environment, "name": resolved.slug,
        "copy_id": snapshot["copy_id"], "source_commit": snapshot["source_commit"],
        "source_origin_commit": snapshot["source_origin_commit"], "source_dir": snapshot["source_dir"],
        "compose_files": list(snapshot["compose_files"]), "native_keys": list(snapshot["native_keys"]),
        "services": [{"name": name, "index": index, "container_id": identifier}
                     for name, index, identifier in snapshot["services"]],
        "selector_digest": "sha256:" + snapshot["fingerprint"]}


def _read_exec_snapshot(owner, remote_name, *, target, name, environment, run, check,
                        docker_socket: tuple[str, int] | None = None,
                        deadline: float | None = None):
    """Metadata only; these plain fields cannot construct execution authority."""
    from sandbox.hosting.lifetime.hoststore import Store, compose_project_for
    from sandbox.hosting.panel_records import read_server_records
    from sandbox.hosting.recovery.repository import RecoveryRepository
    if bool(target) == bool(name):
        raise TargetRefusal("host_target_invalid", "pass exactly one of --target or --name")
    if name and (not isinstance(name, str) or re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", name) is None):
        raise TargetRefusal("host_target_invalid", "invalid stack name")
    if target is not None and not isinstance(target, str):
        raise TargetRefusal("host_target_invalid", "invalid server target")
    pair = parse_target(target) if target else None
    home = Path(owner.sandbox_home)
    inventory = Store(home).peek(int(time.time()))
    if inventory.get("truncated"):
        _refuse(reason="store_truncated")
    matches = [item for item in inventory["records"] if
        ((item.get("project"), item.get("environment")) == pair if pair else item.get("slug") == name)]
    if len(matches) != 1:
        _refuse(reason="lifetime_record_missing" if not matches else "lifetime_record_ambiguous")
    lifetime = matches[0]
    project, env = parse_target(f"{lifetime.get('project')}/{lifetime.get('environment')}")
    if environment and environment != env:
        raise TargetRefusal("host_target_invalid", "environment does not match server target")
    if lifetime.get("state") != "active" or lifetime.get("reap_run") is not None:
        _refuse(BUSY, reason="lifetime_not_active")
    compose_project = compose_project_for(project, env)
    if lifetime.get("compose_project") != compose_project:
        _refuse(reason="lifetime_record_mismatch")
    if any(item.get("compose_project") == compose_project for item in inventory.get("invalid", ())):
        _refuse(reason="lifetime_record_invalid")
    # The summary only names the deployed commit and whether this is a stack. Its
    # apply status, the checkout HEAD, the recovery fences and the compose files'
    # Git state are deploy history that exec does not need: a container found by
    # its Compose labels is what runs, and docker exec fails if it is replaced.
    records = read_server_records(home / "runtime")
    summaries = [item for item in records["targets"] if
                 (item["project"], item["environment"]) == (project, env)
                 and item.get("compose_project") == compose_project]
    summary = summaries[0] if len(summaries) == 1 else {}
    # The summary names the commit an apply started, so only a succeeded one says
    # what runs; otherwise the lifetime record's commit does.
    commit = summary.get("commit") if (summary.get("last_apply") or {}).get("status") == "succeeded" else None
    if not isinstance(commit, str) or re.fullmatch(r"[0-9a-f]{40}", commit) is None:
        commit = lifetime.get("commit")
    if not isinstance(commit, str) or re.fullmatch(r"[0-9a-f]{40}", commit) is None:
        _refuse(reason="summary_missing")
    stack = lifetime.get("kind") == "stack" or bool(summary.get("stack"))
    if lifetime.get("kind") == "stack" and re.fullmatch(r"[0-9a-f]{8}", lifetime.get("copy_id") or "") is None:
        _refuse(reason="lifetime_record_invalid")
    # Effect locks only: an unreadable recovery partition no longer refuses exec. The
    # physical target lease still serializes it with an apply or destroy.
    try:
        hosts = RecoveryRepository().load()["hosts"]
    except (OSError, ValueError, KeyError, TypeError):
        hosts = {}
    keys = sorted(key for key in hosts if isinstance(key, str) and key.split("/")[1:] == [project, env])
    source = home / "deploy-src" / "hosts" / project
    if not source.is_dir() or source.is_symlink() or source.resolve() != source:
        _refuse(reason="source_checkout_missing")
    # Only five known nonsecret labels are requested. No container environment,
    # full inspect/config output or runtime environment file is read or returned.
    projection = ('[{{json (index .Config.Labels "com.docker.compose.project")}},'
                  '{{json (index .Config.Labels "com.docker.compose.project.config_files")}},'
                  '{{json (index .Config.Labels "com.docker.compose.project.working_dir")}},'
                  '{{json (index .Config.Labels "com.docker.compose.service")}},'
                  '{{json (index .Config.Labels "com.docker.compose.container-number")}}]')
    if docker_socket is not None:
        ids, lines = _compose_containers_socket(docker_socket[0], docker_socket[1], compose_project,
                                              check=check, deadline=deadline)
    else:
        ids, lines = _compose_containers(run, compose_project, projection)
    if len(lines) != len(ids):
        _refuse(reason="container_label_mismatch")
    try:
        labels = [json.loads(line) for line in lines]
        if any(not isinstance(item, list) or len(item) != 5 or item[0] != compose_project for item in labels):
            _refuse(reason="container_label_mismatch")
        # Reported, never verified: a re-lay may leave containers of both layouts,
        # so the first well-formed list (absolute, unique paths) in sorted order.
        layouts = sorted({tuple(item[1].split(",")) for item in labels if isinstance(item[1], str)})
        layouts = [paths for paths in layouts if 1 <= len(paths) <= 33 and len(set(paths)) == len(paths)
                   and all(path.startswith("/") for path in paths)]
        if not layouts:
            _refuse(reason="container_label_mismatch")
        paths = layouts[0]
    except (ValueError, TypeError, AttributeError):
        _refuse(reason="container_label_mismatch")
    containers = []
    for identifier, row in zip(ids, labels):
        service, index = row[3:]
        if (not isinstance(service, str) or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", service) is None
                or not isinstance(index, str) or re.fullmatch(r"[1-9][0-9]{0,3}", index) is None):
            _refuse(reason="container_label_mismatch")
        containers.append((service, int(index), identifier))
    containers = tuple(sorted(containers))
    if len({(name, index) for name, index, _ in containers}) != len(containers):
        _refuse(reason="container_duplicate_service")
    # The snapshot and the selector keep Docker's short IDs: the other side may
    # be an older version that computes the selector from those.
    services = tuple((name, index, identifier[:12]) for name, index, identifier in containers)
    if len({identifier for _, _, identifier in services}) != len(services):
        _refuse(reason="container_inspect_failed")
    # The selector binds who runs the target and which containers serve it: the
    # deferred job must exec into what the controller inspected, nothing more.
    digest = hashlib.sha256(json.dumps({"machine": owner.target_identity, "marker": owner.ownership_marker,
        "compose_project": compose_project, "copy_id": lifetime.get("copy_id"), "slug": lifetime.get("slug"),
        "services": services}, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    check()
    resolved = ResolvedTarget(remote_name, project, env,
        "stack" if stack else "plain", str(source), slug=lifetime.get("slug"))
    native_keys = tuple(sorted(set(keys + [resolved.state_key])))
    return {"target": resolved, "copy_id": lifetime.get("copy_id"), "source_commit": commit,
        "source_origin_commit": lifetime.get("commit"), "source_dir": str(source),
        "compose_files": paths, "native_keys": native_keys, "services": services,
        "containers": containers, "fingerprint": digest}
