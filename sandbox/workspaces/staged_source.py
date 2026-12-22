"""One job's source, built straight into its own workspace.

The controller pushes the commit to a ref of its own in the project's deploy
repository and sends one command: commit, archive of the uncommitted files,
their fingerprint and the workspace path. The receiver builds the tree in a
private staging directory, measures it and publishes it. It locks only that
workspace and never reads or writes the repository's working tree, so another
start cannot replace this source and no start waits for another.

Both halves are here because they share one contract. A receiver names it under
its own key of ``job-capabilities``; any other receiver gets the shared checkout.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import random
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import tarfile
import time

from sandbox.services.source_fingerprint import dirty_overlay_fingerprint

CONTRACT = "job.staged-source.v1"
CAPABILITY_KEY = "staged_source_capabilities"
START_REFS, BASE_REFS = "refs/sandbox/start/", "refs/sandbox/base/"
_START_REF = re.compile(re.escape(START_REFS) + r"([0-9]{10})-[0-9a-f]{16}")
# A finished start's commit stays as a base for later pushes: the newest 20.
KEPT_BASES = 20
# Longer than the longest push (3600 s) and staging together.
START_REF_SECONDS = 2 * 3600
STAGE_SECONDS = 240
# Other workspaces one start looks at for leftovers of killed starts.
SWEPT_WORKSPACES = 5
MAX_OVERLAY_BYTES = 640 * 1024 * 1024


# Controller ---------------------------------------------------------------

def new_start_ref() -> str:
    """A ref no other start uses; its name says when it may be removed."""
    return f"{START_REFS}{int(time.time()):010d}-{secrets.token_hex(8)}"


def start_in_progress(ref: str) -> bool:
    match = _START_REF.fullmatch(ref)
    return match is not None and abs(time.time() - int(match[1])) <= START_REF_SECONDS


def workspace_path(source_path: str, label: str) -> str:
    return f"{source_path}-workspace-{hashlib.sha256(label.encode()).hexdigest()[:14]}"


def is_staged(deployed: object) -> bool:
    return isinstance(deployed, dict) and "start_ref" in deployed


def stage_request(source_path: str, label: str, *, sandbox_root: str, deployed: dict,
                  request_id: str | None, project_identity: str | None) -> tuple[str, bytes]:
    """The command and its input for one deployment that only pushed its commit."""
    overlay = deployed["overlay"]
    argv = ["env", f"PYTHONPATH={sandbox_root}", "python3", "-m", "sandbox.workspaces.staged_source",
            "--project", PurePosixPath(source_path).name, "--label", label,
            "--commit", deployed["commit"], "--ref", deployed["start_ref"],
            "--overlay-digest", deployed["dirty_digest"], "--source-identity", deployed["identity"]]
    if request_id:
        argv += ["--request-id", request_id]
    if project_identity:
        argv += ["--project-identity", project_identity]
    return shlex.join(argv), json.dumps(overlay["deleted"]).encode() + b"\n" + overlay["archive"]


def record_measurement(deployed: dict, stdout: str) -> None:
    """Add the content digest the receiver measured; ValueError without a whole receipt."""
    value = json.loads((stdout or "").strip().rpartition("\n")[2] or "null")
    digest = value.get("content_digest") if isinstance(value, dict) and value.get("ok") is True else None
    if not isinstance(digest, str) or re.fullmatch(r"sha256:[0-9a-f]{64}", digest) is None:
        raise ValueError("the remote returned no staged source receipt")
    deployed["content_digest"] = digest


# Receiver -----------------------------------------------------------------

def _git(root: Path, *argv: str, **options) -> str:
    environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    return subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-C", str(root), *argv], env=environment,
                          capture_output=True, text=True, timeout=110, check=True, **options).stdout


def _share_objects(source: Path, target: Path) -> None:
    """Hard-link the immutable objects, as every workspace does.

    A ``git gc`` in the repository writes its pack first and removes old files
    after, so packs are read last, and a file that vanished means: once more.
    """
    from sandbox.workspaces.checkout import _FALLBACK_ERRNOS, _eligible_object
    for attempt in range(3):
        try:
            for directory in sorted(os.listdir(source), key=lambda name: (name == "pack", name)):
                if directory != "pack" and re.fullmatch("[0-9a-f]{2}", directory) is None:
                    continue
                (target / directory).mkdir(exist_ok=True)
                for name in os.listdir(source / directory):
                    if not _eligible_object(Path(directory, name)):
                        continue
                    try:
                        os.link(source / directory / name, target / directory / name, follow_symlinks=False)
                    except FileExistsError:
                        pass
                    except OSError as error:
                        if error.errno not in _FALLBACK_ERRNOS:
                            raise
                        shutil.copy2(source / directory / name, target / directory / name)
            return
        except FileNotFoundError:
            if attempt == 2:
                raise


def _overlay_files(deleted: list[str], archive: bytes) -> list[tarfile.TarInfo]:
    """The files of the archive; ValueError for anything the controller never sends."""
    files = []
    if archive:
        try:
            with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as listing:
                files = listing.getmembers()
        except tarfile.TarError:
            raise ValueError("the archive of uncommitted files is unreadable") from None
    for name in [*deleted, *(member.name for member in files)]:
        parts = Path(name).parts
        if (not parts or name.startswith("/") or "\0" in name or ".." in parts
                or ".git" in (part.lower() for part in parts)):
            raise ValueError("an uncommitted file has an unsafe path")
    if any(not member.isreg() or member.issparse() for member in files):
        raise ValueError("uncommitted files must be regular files")
    if sum(member.size for member in files) > MAX_OVERLAY_BYTES:
        raise ValueError("the uncommitted files are too large")
    return files


def _inside(staging: Path, name: str) -> Path:
    path = staging / name
    if any(parent.is_symlink() for parent in path.parents if parent.is_relative_to(staging)):
        raise ValueError("an uncommitted file is below a symbolic link")
    return path


def _build(repository: Path, staging: Path, commit: str, deleted: list[str],
           files: list[tarfile.TarInfo], archive: bytes) -> None:
    # The last branch marks HEAD as a pushed commit for the cleanup of old workspaces.
    own = f"refs/heads/sandbox-source-{commit}"
    branches = [line for line in _git(repository, "for-each-ref", "--format=update %(refname) %(objectname)",
                                      "refs/heads").splitlines() if line.split()[1] != own]
    # HEAD must not start on a branch that is set below: Git refuses both in one transaction.
    _git(staging, "init", "-q", "--initial-branch=sandbox-unborn")
    _share_objects(repository / ".git" / "objects", staging / ".git" / "objects")
    _git(staging, "update-ref", "--no-deref", "--stdin", input="\n".join(
        [*branches, f"update {own} {commit}", f"update HEAD {commit}", ""]))
    _git(staging, "reset", "-q", "--hard", commit)
    for name in deleted:
        path = _inside(staging, name)
        if path.is_symlink() or path.is_file():
            path.unlink()
            for parent in path.parents:  # Git has no empty directories.
                if parent == staging or os.listdir(parent):
                    break
                parent.rmdir()
    for member in files:
        path = _inside(staging, member.name)
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.is_dir() and not path.is_symlink():
            path.rmdir()  # A submodule's; else it is an error.
        path.unlink(missing_ok=True)
        path.write_bytes(archive[member.offset_data:member.offset_data + member.size])
        path.chmod(member.mode & 0o755)


def _tidy_refs(repository: Path, ref: str, commit: str | None) -> None:
    """Turn a finished start's ref into a push base and drop the ones past their bound."""
    now = int(time.time())
    try:
        if commit is not None:
            _git(repository, "update-ref", "--stdin",
                 input=f"update {BASE_REFS}{now:010d}-{commit} {commit}\ndelete {ref} {commit}\n")
        refs = dict(line.split() for line in _git(
            repository, "for-each-ref", "--format=%(refname) %(objectname)", START_REFS, BASE_REFS).splitlines())
        newest: dict[str, str] = {}
        for name in sorted((name for name in refs if name.startswith(BASE_REFS)), reverse=True):
            newest.setdefault(refs[name], name)
        kept = {*list(newest.values())[:KEPT_BASES], *(name for name in refs if start_in_progress(name))}
        stale = [f"delete {name} {refs[name]}\n" for name in refs if name not in kept]
        if stale:
            _git(repository, "update-ref", "--stdin", input="".join(stale))
    except (OSError, subprocess.SubprocessError):
        pass  # Another start tidies at the same time, or the next one does it.


_LEFTOVER = re.compile(r"\.(.+)\.(?:staging|backup)-[0-9a-f]{16}(?:\.clone)?")


def _sweep(parent_fd: int, own: Path) -> None:
    """Delete what killed starts of some other workspaces left beside them."""
    from sandbox.workspaces.checkout import remove_waste, retire_backups
    from sandbox.workspaces.content import CheckoutAdmissionError, checkout_guard
    names = sorted({match[1] for entry in os.listdir(parent_fd) if (match := _LEFTOVER.fullmatch(entry))})
    for name in random.sample(names, min(len(names), SWEPT_WORKSPACES)):
        try:
            with checkout_guard(own.with_name(name)):  # Held: a publication is running.
                if not own.with_name(name).exists():
                    retire_backups(parent_fd, name)
                remove_waste(parent_fd, name)
        except (CheckoutAdmissionError, OSError):
            continue


def stage(repository, workspace, *, commit: str, overlay_digest: str, deleted: list[str], archive: bytes,
          ref: str, source_identity: str, request_id: str | None = None,
          project_identity: str | None = None) -> str:
    """Publish exactly this commit and overlay to the workspace; returns the measured digest."""
    from sandbox.workspaces.checkout import (
        WorkspaceMaterializationError, _checkout_admission, _failure_detail, _publish,
        plan_materialization, remove_waste)
    from sandbox.workspaces.content import content_digest, managed_checkout_publication
    if dirty_overlay_fingerprint(deleted, archive) != overlay_digest:
        raise WorkspaceMaterializationError("source_content_changed", "the uncommitted files did not arrive whole")
    removed = WorkspaceMaterializationError(  # The clean-up was first.
        "workspace_source_unavailable", "the project's repository was removed during this start")
    try:
        plan = plan_materialization(repository, workspace, source_identity=source_identity, source_commit=commit,
                                    workspace_label="remote", request_id=request_id,
                                    project_identity=project_identity)
        parent_fd = os.open(plan.workspace_path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        raise removed from None
    name = plan.workspace_path.name
    staging = plan.workspace_path.with_name(f".{name}.staging-{secrets.token_hex(8)}")
    step, published = "staging", None
    try:
        files = _overlay_files(deleted, archive)
        with _checkout_admission(plan.workspace_path):
            if (_START_REF.fullmatch(ref) is None
                    or _git(plan.source_path, "for-each-ref", "--format=%(objectname)", ref).strip() != commit):
                raise WorkspaceMaterializationError(
                    "source_ref_changed", "the pushed ref is gone or names another commit")
            replayed = _replayed_content(plan)
            if replayed is not None:
                return replayed
            with managed_checkout_publication(plan.workspace_path):
                try:
                    remove_waste(parent_fd, name)
                    staging.mkdir(mode=0o700)
                    _build(plan.source_path, staging, commit, deleted, files, archive)
                    measured = content_digest(staging, expected_commit=commit)
                    step = "publish"
                    _publish(staging.name, plan, parent_fd, rename=os.rename)
                    published = commit
                finally:
                    remove_waste(parent_fd, name)
        _sweep(parent_fd, plan.workspace_path)
        return measured
    except (OSError, subprocess.SubprocessError, shutil.Error) as error:
        if step == "staging" and not plan.source_path.exists():
            raise removed from None
        if not isinstance(error, subprocess.SubprocessError):
            raise WorkspaceMaterializationError(
                "workspace_materialization_failed", f"workspace materialization failed during {step}",
                _failure_detail(error, step, (plan.workspace_path, staging))) from None
        output = getattr(error, "stderr", None) or ""
        raise WorkspaceMaterializationError(
            "workspace_materialization_failed", "the job source could not be built",
            {"stage": step, "error_type": type(error).__name__, "process_uid": os.geteuid(),
             "reason": str(output).strip()[-200:]}) from None
    except ValueError as error:
        raise WorkspaceMaterializationError("source_content_invalid", str(error)) from None
    finally:
        os.close(parent_fd)
        _tidy_refs(plan.source_path, ref, published)


def _replayed_content(plan) -> str | None:
    """The measured content of this very request's admitted job; any other live job refuses."""
    from sandbox.workspaces.checkout import (
        BUSY_ACTIVE_JOB_OWNS_WORKSPACE, WorkspaceMaterializationError, busy_detail, verified_holder_job_id)
    from sandbox.workspaces.content import active_checkout_rows
    live = active_checkout_rows(plan.workspace_path, request_id=plan.request_id,
                                project_identity=plan.project_identity)
    for row in live[:128]:
        measured = json.loads(row["submission_json"]).get("source", {}).get("content_digest")
        if (plan.request_id is not None and measured is not None and row["request_id"] == plan.request_id
                and row["project_identity"] == plan.project_identity
                and row["source_identity"] == plan.source_identity):
            return measured
    if live:
        raise WorkspaceMaterializationError(
            "workspace_materialization_busy", "an admitted job still owns the checkout",
            busy_detail(BUSY_ACTIVE_JOB_OWNS_WORKSPACE, holder_job_id=verified_holder_job_id(live)))
    return None


def _main(argv: list[str] | None = None) -> int:
    from sandbox.resources.host_guard import host_runtime
    from sandbox.workspaces.checkout import WorkspaceMaterializationError
    parser = argparse.ArgumentParser(add_help=False)
    for name in ("--project", "--label", "--commit", "--ref", "--overlay-digest", "--source-identity"):
        parser.add_argument(name, required=True)
    parser.add_argument("--request-id")
    parser.add_argument("--project-identity")
    args = vars(parser.parse_args(argv))
    try:
        deleted = json.loads(sys.stdin.buffer.readline(MAX_OVERLAY_BYTES))
        archive = sys.stdin.buffer.read(MAX_OVERLAY_BYTES)
        if not isinstance(deleted, list) or any(not isinstance(name, str) for name in deleted):
            raise ValueError
        project = args.pop("project")
        if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,199}", project) is None:
            raise ValueError
        repository = str(host_runtime().parent / "deploy-src" / project)
        payload = {"ok": True, "content_digest": stage(
            repository, workspace_path(repository, args.pop("label")), deleted=deleted, archive=archive, **args)}
    except ValueError:
        payload = {"ok": False, "code": "source_content_changed", "error": "the staging input is incomplete"}
    except WorkspaceMaterializationError as error:
        payload = {"ok": False, "code": error.code, "error": str(error),
                   **({"detail": error.detail} if error.detail else {})}
    print(json.dumps(payload, separators=(",", ":")))
    return 0 if payload["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(_main())
