"""Read an existing owner's deployed exec selector without controller history.

Lifetime copy, successful server summary, Git revision and current Docker
Compose labels must agree. Nothing here adopts, claims, repairs or deploys a
target. Missing historical evidence remains unavailable.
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
# The last apply ran but its delivery stayed incomplete (panel status "unverified"),
# most often because no runtime revision is declared. Not busy: retrying cannot help.
UNVERIFIED = "host_target_unverified"
UNVERIFIED_MESSAGE = "the last apply ran but its delivery was not verified; check sb host status, then re-apply"
# Missing required evidence (or no recorded reason) is usually an undeclared runtime revision.
UNVERIFIED_REVISION_MESSAGE = ("the last apply ran but its delivery was not verified; a hosted target needs a "
                               "declared runtime revision: set deploy.derived_environment APP_SOURCE_REVISION: "
                               "pushed_commit_sha, forward it on every service, then re-apply")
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
        matches = [identifier for name, index, identifier in self.services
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
        if len(ids) > 64 or any(re.fullmatch(r"[0-9a-f]{12,64}", item) is None for item in ids):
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
        short_ids = [item[:12] for item in ids]
        if len(set(short_ids)) != len(ids):
            _refuse(reason="container_inspect_failed")
        return short_ids, lines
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
               "--format", "{{.ID}}"]
    for _ in range(_SCANS):
        ids = _output(run, listing, reason="container_inspect_failed").splitlines()
        if not ids:
            _refuse(reason="containers_missing")
        if len(ids) > 64 or any(re.fullmatch(r"[0-9a-f]{12,64}", item) is None for item in ids):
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


def _git_metadata(source, *args):
    return ['git', '--no-replace-objects', '-c', 'core.hooksPath=/dev/null',
            '-c', 'core.fsmonitor=false', '-c', 'protocol.allow=never', '-C', str(source), *args]


def _verify_compose_file(run, source, relative):
    # Compare the deployed bytes to the committed blob without index refresh,
    # diff/textconv or clean/smudge filters. Even read-only Git index/diff
    # commands can execute repository-configured helpers.
    blob = _output(run, _git_metadata(source, 'rev-parse', '--verify', 'HEAD:' + relative),
                   reason="compose_file_uncommitted", locator=relative)
    if (re.fullmatch(r'[0-9a-f]{40}', blob) is None
            or _output(run, _git_metadata(source, 'cat-file', '-t', blob),
                       reason="compose_file_uncommitted", locator=relative) != 'blob'):
        _refuse(reason="compose_file_uncommitted", locator=relative)
    if _output(run, _git_metadata(source, 'hash-object', '--no-filters', '--', relative),
               reason="compose_file_drift", locator=relative) != blob:
        _refuse(reason="compose_file_drift", locator=relative)


def _verify_compose_files(run, source, relatives):
    """``_verify_compose_file`` for every file in two Git processes, not three each.

    ``ls-tree`` names each committed blob and ``hash-object --no-filters``
    hashes the deployed bytes; neither refreshes the index or runs filters.
    The first file in order that is uncommitted or drifted is refused, as the
    per-file check does. If either batch command fails, the per-file check
    runs so the refusal names the exact file.

    ``ls-tree`` output is read line by line, not with ``-z``: the process
    runners redact their output, which strips NUL bytes (feedback 5e2e2fe4).
    A path Git quotes (control or non-ASCII characters) cannot be matched by
    line, so the per-file check decides those files.
    """
    if not relatives:
        return
    tree = run(_git_metadata(source, '--literal-pathspecs', 'ls-tree', '--full-tree', 'HEAD',
                             '--', *relatives))
    hashed = run(_git_metadata(source, '--literal-pathspecs', 'hash-object', '--no-filters', '--',
                               *relatives))
    if (tree.returncode or tree.stderr or hashed.returncode or hashed.stderr
            or len(tree.stdout or "") > 65536 or len(hashed.stdout or "") > 65536):
        for relative in relatives:
            _verify_compose_file(run, source, relative)
        _refuse(reason="probe_failed")
    committed = {}
    for entry in (tree.stdout or "").split("\n"):
        meta, tab, path = entry.partition("\t")
        fields = meta.split(" ")
        if tab and path.startswith('"'):
            for relative in relatives:
                _verify_compose_file(run, source, relative)
            return
        if tab and len(fields) == 3:
            committed[path] = (fields[1], fields[2])
    hashes = (hashed.stdout or "").split()
    if len(hashes) != len(relatives):
        _refuse(reason="probe_failed")
    for relative, digest in zip(relatives, hashes):
        kind, blob = committed.get(relative, (None, None))
        if kind != "blob" or blob is None or re.fullmatch(r'[0-9a-f]{40}', blob) is None:
            _refuse(reason="compose_file_uncommitted", locator=relative)
        if digest != blob:
            _refuse(reason="compose_file_drift", locator=relative)


def read_owner_exec_selection(entry, *, target=None, name=None, environment=None,
                              expected_selector_digest=None):
    from sandbox.hosting.server_cli_target import require_owner_target
    context = require_owner_target(entry)
    if expected_selector_digest is not None and (not isinstance(expected_selector_digest, str)
            or re.fullmatch(r"sha256:[0-9a-f]{64}", expected_selector_digest) is None):
        raise TargetRefusal("host_target_invalid", "expected server selector digest is invalid")
    snapshot = _read_exec_snapshot(context.owner, entry.remote_name,
        target=target, name=name, environment=environment,
        run=lambda argv: entry.process(shlex.join(argv), timeout=30), check=entry.require_current)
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
        result = BoundedProcessRunner(max_output=65536, terminate_on_output_limit=True).run(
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
    from sandbox.hosting.host_exec import busy_reason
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
    records = read_server_records(home / "runtime")
    summaries = [item for item in records["targets"] if
                 (item["project"], item["environment"]) == (project, env)]
    if len(summaries) != 1:
        _refuse(reason="summary_missing" if not summaries else "summary_ambiguous")
    summary = summaries[0]
    commit = summary.get("commit")
    if (summary["last_apply"]["status"] == "unverified" and summary["compose_project"] == compose_project
            and isinstance(commit, str) and re.fullmatch(r"[0-9a-f]{40}", commit) is not None):
        reason = summary["last_apply"].get("reason")
        raise TargetRefusal(UNVERIFIED, UNVERIFIED_REVISION_MESSAGE
                            if reason in (None, "required_evidence_missing") else UNVERIFIED_MESSAGE)
    if (summary["last_apply"]["status"] != "succeeded"
            or summary["compose_project"] != compose_project
            or not isinstance(commit, str) or re.fullmatch(r"[0-9a-f]{40}", commit) is None):
        _refuse(BUSY, reason="last_apply_not_succeeded")
    stack = summary.get("stack")
    if lifetime.get("kind") == "stack":
        if (not stack or stack.get("slug") != lifetime.get("slug")
                or stack.get("commit") != lifetime.get("commit")
                or stack.get("ports") != lifetime.get("ports")
                or re.fullmatch(r"[0-9a-f]{8}", lifetime.get("copy_id") or "") is None):
            _refuse(reason="summary_lifetime_mismatch")
    elif commit != lifetime.get("commit"):
        _refuse(reason="summary_lifetime_mismatch")
    repository = RecoveryRepository()
    state = repository.load()
    if getattr(state, "unreadable", ()):
        # A damaged partition contains only an opaque key hash; it cannot be
        # proven unrelated to the selected physical target or alias set.
        _refuse(reason="recovery_repo_unreadable")
    keys = sorted(key for key in state["hosts"] if
                  isinstance(key, str) and key.split("/")[1:] == [project, env])
    for key in keys:
        if not isinstance(state["hosts"][key], dict):
            _refuse(reason="recovery_record_invalid")
        if busy_reason(state["hosts"][key], None):
            _refuse(BUSY, reason="recovery_operation_active")
    source = home / "deploy-src" / "hosts" / project
    if not source.is_dir() or source.is_symlink() or source.resolve() != source:
        _refuse(reason="source_checkout_missing")
    if _output(run, _git_metadata(source, 'rev-parse', '--verify', 'HEAD'),
               reason="source_checkout_unreadable") != commit:
        _refuse(reason="source_revision_mismatch")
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
        if any(not isinstance(item, list) or len(item) != 5 or item[:3] != labels[0][:3] for item in labels):
            _refuse(reason="container_label_mismatch")
        observed_project, config_files, working = labels[0][:3]
        if observed_project != compose_project:
            _refuse(reason="container_label_mismatch")
        paths = tuple(config_files.split(","))
    except (ValueError, TypeError, AttributeError):
        _refuse(reason="container_label_mismatch")
    services = []
    for identifier, row in zip(ids, labels):
        service, index = row[3:]
        if (not isinstance(service, str) or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", service) is None
                or not isinstance(index, str) or re.fullmatch(r"[1-9][0-9]{0,3}", index) is None):
            _refuse(reason="container_label_mismatch")
        services.append((service, int(index), identifier))
    services = tuple(sorted(services))
    if len({(name, index) for name, index, _ in services}) != len(services):
        _refuse(reason="container_duplicate_service")
    override = home / "runtime" / "hosts" / project / env / "compose.override.yml"
    if not 2 <= len(paths) <= 33 or paths[-1] != str(override):
        _refuse(reason="compose_files_mismatch")
    if working != str(Path(paths[0]).parent):
        _refuse(reason="compose_files_mismatch")
    relatives = []
    for raw in paths:
        path = Path(raw)
        if path != override and (source not in path.parents or path.suffix not in {".yml", ".yaml", ".json"}):
            _refuse(reason="compose_file_outside_source")
        # Only a path proven inside the deployed source is named, relative to it.
        locator = None if path == override else path.relative_to(source).as_posix()
        if not path.is_file() or path.is_symlink() or path.resolve() != path:
            _refuse(reason="compose_override_missing" if path == override else "compose_file_missing",
                    locator=locator)
        if path != override:
            relatives.append(locator)
    _verify_compose_files(run, source, relatives)
    # Bind measured public source/manifest selection and runtime container set,
    # not provider bytes or opaque owner claims from the controller.
    digest = hashlib.sha256(json.dumps({"lifetime": lifetime, "summary": summary,
        "machine": owner.target_identity, "marker": owner.ownership_marker,
        "runtime_revision": owner.runtime_revision,
        "services": services, "labels": labels[0][:3], "keys": keys},
        sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    check()
    resolved = ResolvedTarget(remote_name, project, env,
        "stack" if stack else "plain", str(source), slug=lifetime.get("slug"))
    native_keys = tuple(sorted(set(keys + [resolved.state_key])))
    return {"target": resolved, "copy_id": lifetime.get("copy_id"), "source_commit": commit,
        "source_origin_commit": lifetime.get("commit"), "source_dir": str(source),
        "compose_files": paths, "native_keys": native_keys, "services": services, "fingerprint": digest}
