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
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import subprocess
import sys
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
# Killed publications of other workspaces put right by one start.
RECOVERED_WORKSPACES = 5
MAX_OVERLAY_BYTES = 640 * 1024 * 1024


# Controller ---------------------------------------------------------------

def new_start_ref() -> str:
    """A ref no other start uses; its name says when it may be removed."""
    return f"{START_REFS}{int(time.time()):010d}-{secrets.token_hex(8)}"


def is_staged(deployed: object) -> bool:
    return isinstance(deployed, dict) and "start_ref" in deployed


def stage_request(source_path: str, workspace_path: str, *, sandbox_root: str, deployed: dict,
                  request_id: str | None, project_identity: str | None) -> tuple[str, bytes]:
    """The command and its input for one deployment that only pushed its commit."""
    overlay = deployed["overlay"]
    argv = ["env", f"PYTHONPATH={sandbox_root}", "python3", "-m", "sandbox.workspaces.staged_source",
            "--repository", source_path, "--workspace", workspace_path,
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


def _build(repository: Path, staging: Path, commit: str, deleted: list[str], archive: bytes) -> None:
    # The last branch marks HEAD as a pushed commit for the cleanup of old workspaces.
    own = f"refs/heads/sandbox-source-{commit}"
    branches = [line for line in _git(repository, "for-each-ref", "--format=update %(refname) %(objectname)",
                                      "refs/heads").splitlines() if line.split()[1] != own]
    _git(staging, "init", "-q")
    _share_objects(repository / ".git" / "objects", staging / ".git" / "objects")
    _git(staging, "update-ref", "--no-deref", "--stdin", input="\n".join(
        [*branches, f"update {own} {commit}", f"update HEAD {commit}", ""]))
    _git(staging, "reset", "-q", "--hard", commit)
    if deleted:
        names = "\0".join("./" + name for name in deleted).encode("utf-8", "surrogateescape")
        subprocess.run(["xargs", "-0", "rm", "-f", "--"], input=names, cwd=staging,
                       capture_output=True, timeout=30, check=True)
    if archive:
        subprocess.run(["tar", "-xf", "-", "-C", str(staging)], input=archive,
                       capture_output=True, timeout=110, check=True)


def _tidy_refs(repository: Path, ref: str, commit: str | None) -> None:
    """Turn a finished start's ref into a push base and drop the ones past their bound."""
    now = int(time.time())
    try:
        if commit is not None:
            _git(repository, "update-ref", "--stdin",
                 input=f"update {BASE_REFS}{now:010d}-{commit} {commit}\ndelete {ref}\n")
        names = _git(repository, "for-each-ref", "--format=%(refname)", "refs/sandbox").split()
        stale = [name for name in names if (match := _START_REF.fullmatch(name))
                 and now - int(match[1]) > START_REF_SECONDS]
        newest: dict[str, str] = {}
        bases = sorted((name for name in names if name.startswith(BASE_REFS)), reverse=True)
        for name in bases:
            newest.setdefault(name.rpartition("-")[2], name)
        stale += set(bases) - set(list(newest.values())[:KEPT_BASES])
        if stale:
            _git(repository, "update-ref", "--stdin", input="".join(f"delete {name}\n" for name in stale))
    except (OSError, subprocess.SubprocessError):
        pass  # Another start tidies at the same time, or the next one does it.


def _recover_others(parent_fd: int, own: Path) -> None:
    from sandbox.workspaces.checkout import WorkspaceMaterializationError
    from sandbox.workspaces.content import CheckoutAdmissionError, checkout_guard
    from sandbox.workspaces.publication import publication_leftovers, recover_publication
    left = publication_leftovers(parent_fd)
    left.pop(own.name, None)
    for name in sorted(left)[:RECOVERED_WORKSPACES]:
        try:
            with checkout_guard(own.with_name(name)):  # Held: that publication is running.
                recover_publication(parent_fd, name, publication_leftovers(parent_fd).get(name, {}))
        except (CheckoutAdmissionError, WorkspaceMaterializationError, OSError, ValueError):
            continue


def stage(repository, workspace, *, commit: str, overlay_digest: str, deleted: list[str], archive: bytes,
          ref: str, source_identity: str, request_id: str | None = None,
          project_identity: str | None = None) -> str:
    """Publish exactly this commit and overlay to the workspace; returns the measured digest."""
    from sandbox.workspaces.checkout import (
        WorkspaceMaterializationError, _checkout_admission, _failure_detail, plan_materialization)
    from sandbox.workspaces.content import content_digest, managed_checkout_publication
    from sandbox.workspaces.publication import discard_staging, publish, recover_workspace
    if (_START_REF.fullmatch(ref) is None or dirty_overlay_fingerprint(deleted, archive) != overlay_digest
            or any(not name or "\0" in name or name.startswith("/") or ".." in Path(name).parts
                   for name in deleted)):
        raise WorkspaceMaterializationError("source_content_changed", "the uncommitted files did not arrive whole")
    plan = plan_materialization(repository, workspace, source_identity=source_identity, source_commit=commit,
                                workspace_label="remote", request_id=request_id,
                                project_identity=project_identity)
    parent_fd = os.open(plan.workspace_path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    staging = plan.workspace_path.with_name(f".{plan.workspace_path.name}.staging-{secrets.token_hex(8)}")
    step, published = "staging", None
    try:
        with _checkout_admission(plan.workspace_path):
            replayed = _replayed_content(plan)
            if replayed is not None:
                return replayed
            with managed_checkout_publication(plan.workspace_path):
                recover_workspace(plan.workspace_path)
                try:
                    staging.mkdir(mode=0o700)
                    _build(plan.source_path, staging, commit, deleted, archive)
                    measured = content_digest(staging, expected_commit=commit)
                    step = "publish"
                    publish(staging.name, plan, parent_fd, rename=os.rename)
                    published = commit
                finally:
                    try:
                        discard_staging(parent_fd, plan.workspace_path.name, staging.name)
                    except OSError:
                        pass  # Published, or the next start removes it.
        _recover_others(parent_fd, plan.workspace_path)
        return measured
    except subprocess.SubprocessError as error:
        output = getattr(error, "stderr", None) or b""
        raise WorkspaceMaterializationError(
            "workspace_materialization_failed", "the job source could not be built",
            {"stage": step, "error_type": type(error).__name__, "process_uid": os.geteuid(), "reason": (
                output if isinstance(output, str) else output.decode(errors="replace")).strip()[-200:]}) from None
    except (OSError, shutil.Error) as error:
        roots = (plan.workspace_path, staging)
        raise WorkspaceMaterializationError(
            "workspace_materialization_failed", f"workspace materialization failed during {step}",
            _failure_detail(error, step, roots)) from None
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
    from sandbox.workspaces.checkout import WorkspaceMaterializationError
    parser = argparse.ArgumentParser(add_help=False)
    for name in ("--repository", "--workspace", "--commit", "--ref", "--overlay-digest", "--source-identity"):
        parser.add_argument(name, required=True)
    parser.add_argument("--request-id")
    parser.add_argument("--project-identity")
    args = vars(parser.parse_args(argv))
    try:
        deleted = json.loads(sys.stdin.buffer.readline(MAX_OVERLAY_BYTES))
        archive = sys.stdin.buffer.read(MAX_OVERLAY_BYTES)
        if not isinstance(deleted, list) or any(not isinstance(name, str) for name in deleted):
            raise ValueError
        payload = {"ok": True, "content_digest": stage(
            args.pop("repository"), args.pop("workspace"), deleted=deleted, archive=archive, **args)}
    except ValueError:
        payload = {"ok": False, "code": "source_content_changed", "error": "the staging input is incomplete"}
    except WorkspaceMaterializationError as error:
        payload = {"ok": False, "code": error.code, "error": str(error),
                   **({"detail": error.detail} if error.detail else {})}
    print(json.dumps(payload, separators=(",", ":")))
    return 0 if payload["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(_main())
