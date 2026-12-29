"""Resolve ``--target`` / ``--name`` to a recorded hosted target (spec 074).

A recorded stack wins: its rendered manifest under ``runtime/stacks/<slug>/``
is used, never the template in the current directory. Any other target is
read from the manifest in ``--project-dir`` (hosting records store no manifest
location), which must declare the same project. Either way the target must be
recorded for that remote in this controller's hosting state.
"""
from __future__ import annotations

import os
import re
import shlex
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import sandbox.core._hosting as hosting
from sandbox.core._hosting import HostingRefusal
from sandbox.hosting import stack_registry, stack_template
from sandbox.hosting.names import TARGET_PART_RE
from sandbox.hosting.endpoints.models import OwnerLocal

_SLUG_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")

TARGET_INVALID = "host_target_invalid"
TARGET_UNKNOWN = "host_target_unknown"
TARGET_BUSY = "host_target_busy"


class TargetRefusal(HostingRefusal):
    """A ``--target`` / ``--name`` selection that names no usable target."""


@dataclass(frozen=True)
class ResolvedTarget:
    remote: str
    project: str
    environment: str
    kind: Literal["stack", "plain"]
    project_dir: str
    slug: str | None = None
    last_apply_job_id: str | None = None

    @property
    def label(self) -> str:
        return f"{self.project}/{self.environment}"

    @property
    def state_key(self) -> str:
        return f"{self.remote}/{self.project}/{self.environment}"


@dataclass(frozen=True)
class ResolvedLocalTarget:
    owner: OwnerLocal
    project: str
    environment: str
    project_dir: str
    slug: str
    incarnation: str
    last_apply_job_id: str | None = None
    kind: Literal["stack"] = "stack"

    @property
    def remote(self) -> None:
        return None

    @property
    def label(self) -> str:
        return f"{self.project}/{self.environment}"

    @property
    def state_key(self) -> str:
        from sandbox.hosting.endpoints.repository import owner_state_key
        return owner_state_key(self.project, self.environment)


def resolve_local(owner: OwnerLocal, *, name: str | None,
                  environment: str | None = None) -> ResolvedLocalTarget:
    """Resolve only a recorded owner stack; no caller manifest or path override."""
    return _resolve_local(owner, name=name, environment=environment, creation=False)


def resolve_local_apply(owner: OwnerLocal, *, name: str | None,
                        environment: str | None = None) -> ResolvedLocalTarget:
    """Admit only the original recorded durable child, including first apply.

    Unlike ordinary recorded selection this can precede a deployed host record.
    Genuine job/process/source evidence and the parent's exact request/job
    binding replace that one requirement, never a public bypass flag.
    """
    return _resolve_local(owner, name=name, environment=environment, creation=True)


def _resolve_local(owner: OwnerLocal, *, name: str | None,
                   environment: str | None, creation: bool) -> ResolvedLocalTarget:
    import os
    import stat
    from sandbox.hosting.endpoints.local import require_current
    from sandbox.hosting.endpoints.repository import owner_record

    require_current(owner)
    if not isinstance(name, str) or not _SLUG_RE.fullmatch(name):
        raise TargetRefusal(TARGET_INVALID, "--here target selection requires a recorded --name")
    path = stack_registry.registry_path()
    try:
        details = path.lstat()
    except OSError:
        raise TargetRefusal(TARGET_UNKNOWN, "owner stack registry is unavailable") from None
    if (not stat.S_ISREG(details.st_mode) or details.st_uid != os.geteuid()
            or stat.S_IMODE(details.st_mode) != 0o600 or details.st_nlink != 1):
        raise TargetRefusal(TARGET_INVALID, "owner stack registry is unsafe")
    registry = stack_registry.Registry(stack_registry.read(), path)
    record = registry.get_for_endpoint(owner, name)
    if record is None:
        raise TargetRefusal(TARGET_UNKNOWN, "no stack with this name belongs to the owner endpoint")
    if not isinstance(record.get("copy_id"), str) or not re.fullmatch(r"[0-9a-f]{8}", record["copy_id"]):
        raise TargetRefusal(TARGET_INVALID, "owner stack copy identity is unavailable")
    project, env = parse_target(f"{record.get('project')}/{record.get('environment')}")
    if environment is not None and environment != env:
        raise TargetRefusal(TARGET_INVALID, "environment does not match the recorded owner stack")
    incarnation = record.get("incarnation")
    if not isinstance(incarnation, str) or not re.fullmatch(r"i-[0-9a-f]{32}", incarnation):
        raise TargetRefusal(TARGET_INVALID, "owner stack incarnation is unavailable")
    if (record.get("owner_authority_digest") != owner.authority_digest
            or record.get("owner_revision") != owner.revision):
        raise TargetRefusal(TARGET_INVALID, "owner stack policy or installed revision changed")
    if not creation:
        host = owner_record(owner, project, env)
        if host.get("incarnation") != incarnation:
            raise TargetRefusal(TARGET_INVALID, "owner stack and host incarnation disagree")
    directory = stack_registry.stack_dir(name)
    expected = directory / stack_template.MANIFEST_NAME
    manifest = Path(record.get("manifest") or expected)
    if manifest != expected:
        raise TargetRefusal(TARGET_INVALID, "owner manifest must remain in its recorded stack directory")
    for item in (stack_registry.stacks_dir(), directory, manifest):
        try:
            observed = item.lstat()
        except OSError:
            raise TargetRefusal(TARGET_UNKNOWN, "recorded owner manifest is unavailable") from None
        if (stat.S_ISLNK(observed.st_mode) or observed.st_uid != owner.uid
                or stat.S_IMODE(observed.st_mode) & 0o022):
            raise TargetRefusal(TARGET_INVALID, "recorded owner manifest path is unsafe")
        if item != manifest and not stat.S_ISDIR(observed.st_mode):
            raise TargetRefusal(TARGET_INVALID, "recorded owner stack directory is invalid")
        if item == manifest and (not stat.S_ISREG(observed.st_mode) or observed.st_nlink != 1):
            raise TargetRefusal(TARGET_INVALID, "recorded owner manifest must be a private regular file")
    if manifest != expected or not manifest.is_file():
        raise TargetRefusal(TARGET_INVALID, "owner manifest must remain in its recorded stack directory")
    validated = hosting.validate_manifest(directory, env)
    if validated.get("project") != project:
        raise TargetRefusal(TARGET_INVALID, "recorded owner manifest project changed")
    if creation:
        from sandbox.delivery.admission import validate_durable_context
        import time
        context = validate_durable_context(validated["project_root"])
        # job-start may launch its child just before the parent persists job_id.
        # Wait only for that bounded record publication; never submit or infer it.
        deadline = time.monotonic() + 5
        while True:
            current = stack_registry.Registry(stack_registry.read(), path).get_for_endpoint(owner, name)
            last = (current or {}).get("last_apply") or {}
            if (not current or current.get("incarnation") != incarnation
                    or current.get("copy_id") != record.get("copy_id")
                    or current.get("manifest") != str(manifest)
                    or current.get("owner_authority_digest") != owner.authority_digest
                    or current.get("owner_revision") != owner.revision
                    or last.get("request_id") != context["request_id"]
                    or last.get("commit") != context["source_commit"]):
                raise TargetRefusal(TARGET_INVALID, "durable child does not own the recorded stack request")
            if last.get("job_id") is not None:
                if last["job_id"] != context["job_id"]:
                    raise TargetRefusal(TARGET_INVALID, "durable child job binding changed")
                record = current
                break
            if time.monotonic() >= deadline:
                raise TargetRefusal(TARGET_BUSY, "parent job binding is not yet authoritative")
            time.sleep(0.05)
    return ResolvedLocalTarget(owner, project, env, str(directory), name, incarnation,
                               (record.get("last_apply") or {}).get("job_id") or None)


def parse_target(value: object) -> tuple[str, str]:
    parts = str(value or "").strip().split("/")
    if len(parts) != 2 or not all(TARGET_PART_RE.fullmatch(part) for part in parts):
        raise TargetRefusal(TARGET_INVALID, "--target must be <project>/<environment>")
    return parts[0], parts[1]


def _stack_record(registry: dict, remote_name: str, *, slug: str | None = None,
                  project: str | None = None, environment: str | None = None) -> dict | None:
    matches = [
        record for key, record in (registry.get("stacks") or {}).items()
        if isinstance(record, dict) and record.get("remote") == remote_name
        and (record.get("slug") == slug if slug is not None else
             record.get("project") == project and record.get("environment") == environment)
    ]
    for record in matches:
        # A record is trusted only under its own key and with a path-safe slug.
        record_slug = record.get("slug")
        if not isinstance(record_slug, str) or not _SLUG_RE.fullmatch(record_slug) \
                or registry["stacks"].get(stack_registry.record_key(remote_name, record_slug)) is not record:
            raise TargetRefusal(TARGET_INVALID, "the stack registry holds a malformed stack record")
    if len(matches) > 1:
        raise TargetRefusal(TARGET_INVALID, "more than one recorded stack matches; use --name")
    return matches[0] if matches else None


def _stack_directory(record: dict, *, server_listing: str | None = None) -> str:
    slug = str(record.get("slug") or "")
    expected = stack_registry.stack_dir(slug)
    expected_manifest = expected / stack_template.MANIFEST_NAME
    locator = record.get("manifest") or str(expected_manifest)
    if not isinstance(locator, str):
        raise TargetRefusal(TARGET_INVALID, f"stack {slug} has an invalid manifest location")
    manifest = Path(locator)
    if server_listing is not None:
        if manifest != expected_manifest:
            raise TargetRefusal(TARGET_INVALID, f"stack {slug} records a manifest outside its runtime directory")
        for path, is_directory in ((expected.parent, True), (expected, True), (manifest, False)):
            try:
                details = path.lstat()
            except OSError:
                raise TargetRefusal(TARGET_UNKNOWN, f"server stack {slug} has no readable rendered manifest; "
                                    f"check `{server_listing}` and the last apply job") from None
            if (details.st_uid != os.geteuid() or details.st_mode & 0o022
                    or (is_directory and not stat.S_ISDIR(details.st_mode))
                    or (not is_directory and (not stat.S_ISREG(details.st_mode) or details.st_nlink != 1))):
                raise TargetRefusal(TARGET_INVALID, f"server stack {slug} has an unsafe rendered manifest path")
        return str(expected)
    if manifest.resolve() != expected_manifest.resolve():
        raise TargetRefusal(
            TARGET_INVALID, f"stack {slug} records a manifest outside its runtime directory")
    if not manifest.is_file():
        raise TargetRefusal(
            TARGET_UNKNOWN,
            f"stack {slug} has no rendered manifest on this controller; run `sb host stack up` again")
    return str(expected)


# Stacks and targets are this controller's own records; another controller's
# (or the server's own) are not looked up, so say where the command works.
_ELSEWHERE = ("; a target another controller applied resolves only there: run the "
              "command from that controller's checkout")


def resolve(remote_name: str | None, *, target: str | None = None, name: str | None = None,
            project_dir: str | None = None, environment: str | None = None,
            state: dict | None = None, registry: dict | None = None,
            server_records_only: bool = False) -> ResolvedTarget:
    """Return the recorded target named by ``target`` or stack ``name``."""
    if not remote_name:
        raise TargetRefusal(TARGET_INVALID, "--remote is required with --target or --name")
    if bool(target) == bool(name):
        raise TargetRefusal(TARGET_INVALID, "pass exactly one of --target or --name")
    server_listing = (shlex.join(["sb", "host", "stack", "list", "--remote", remote_name, "--json"])
                      if server_records_only else None)
    registry = stack_registry.read() if registry is None else registry
    if name:
        if server_records_only and not _SLUG_RE.fullmatch(name):
            raise TargetRefusal(TARGET_INVALID, "--name must be a recorded stack slug")
        record = _stack_record(registry, remote_name, slug=name)
        if record is None:
            if server_listing is not None:
                raise TargetRefusal(TARGET_UNKNOWN, f"the server has no recorded stack named {name}; "
                                    f"check `{server_listing}`")
            raise TargetRefusal(
                TARGET_UNKNOWN,
                f"no stack named {name!r} is recorded for remote {remote_name}; "
                f"see `sb host stack list --remote {remote_name}`" + _ELSEWHERE)
        project, env = parse_target(f"{record.get('project')}/{record.get('environment')}")
    else:
        project, env = parse_target(target)
        record = _stack_record(registry, remote_name, project=project, environment=env)
        if record is None and server_listing is not None:
            raise TargetRefusal(TARGET_UNKNOWN, f"the server has no recorded stack for {project}/{env}; "
                                f"check `{server_listing}` or pass the original project's --project-dir "
                                "for a target applied from a checkout")
    if environment and environment != env:
        raise TargetRefusal(
            TARGET_INVALID, f"--environment {environment} does not match target {project}/{env}")
    state = hosting.load_host_state() if state is None else state
    if f"{remote_name}/{project}/{env}" not in (state.get("hosts") or {}):
        if server_listing is not None:
            last_apply = record.get("last_apply")
            job_id = last_apply.get("job_id") if isinstance(last_apply, dict) else None
            if isinstance(job_id, str) and re.fullmatch(r"(?:[0-9a-f]{16}|[0-9a-f]{32})", job_id):
                follow_up = shlex.join(["sb", "job-status", job_id, "--remote", remote_name, "--json"])
            else:
                follow_up = server_listing
            raise TargetRefusal(TARGET_UNKNOWN, f"the server has no apply record for {project}/{env}; "
                                f"check `{follow_up}`")
        hint = (f"; stack {record.get('slug')} has no successful apply yet (`sb host stack list`)"
                if record is not None else "")
        raise TargetRefusal(
            TARGET_UNKNOWN,
            f"{project}/{env} is not recorded in this controller's hosting state for "
            f"remote {remote_name}{hint}" + _ELSEWHERE)
    if record is not None:
        return ResolvedTarget(
            remote=remote_name, project=project, environment=env, kind="stack",
            project_dir=_stack_directory(record, server_listing=server_listing), slug=str(record["slug"]),
            last_apply_job_id=(record.get("last_apply") or {}).get("job_id") or None)
    directory = str(Path(project_dir or ".").resolve())
    if not Path(directory).is_file() and not (Path(directory) / "sandbox.hosting.yml").is_file():
        raise TargetRefusal(
            TARGET_UNKNOWN,
            f"{project}/{env} is recorded for remote {remote_name}, but {directory} has no "
            "sandbox.hosting.yml; run this in the target's checkout or pass --project-dir CHECKOUT")
    try:
        validated = hosting.validate_manifest(directory, env)
    except stack_template.StackTemplateError as exc:
        if exc.code != stack_template.TEMPLATE_REQUIRED:
            raise
        raise TargetRefusal(
            TARGET_UNKNOWN,
            f"no stack recorded for remote {remote_name} has target {project}/{env}, and "
            f"{directory} holds a stack template, not that target's manifest") from None
    if validated.get("project") != project:
        raise TargetRefusal(
            TARGET_UNKNOWN,
            f"the manifest in {directory} declares project {validated.get('project')!r}, "
            f"not {project!r}; pass the target's --project-dir")
    return ResolvedTarget(remote=remote_name, project=project, environment=env,
                          kind="plain", project_dir=directory)
