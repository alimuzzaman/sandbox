"""Commit-pinned local hosting source publication under held target authority."""
from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
import re
import stat
from typing import Protocol

from sandbox.services.environment import compatible_subprocess_environment
from sandbox.services.process import BoundedProcessRunner
from sandbox.workspaces.checkout import materialization_lock_name

from .local import require_current
from .models import EndpointRefusal, OwnerLocal


class SourceAuthority(Protocol):
    """The caller owns admission, incarnation and canonical target fencing."""

    def require_source(self, endpoint: OwnerLocal, project: str) -> None: ...


def _directory(path: Path, uid: int, *, create: bool = False) -> None:
    if create:
        try:
            path.mkdir(mode=0o700)
        except FileExistsError:
            pass
    try:
        observed = path.lstat()
    except OSError:
        raise EndpointRefusal("host_source_unavailable", "source directory is unavailable") from None
    if (not stat.S_ISDIR(observed.st_mode) or observed.st_uid != uid
            or stat.S_IMODE(observed.st_mode) & 0o022):
        raise EndpointRefusal("host_source_invalid", "source directory has unsafe ownership or mode")


def _git(root: Path, *arguments: str, timeout: int = 120) -> str:
    # No credential helpers, prompts, hooks, lazy object downloads or submodules.
    environment = compatible_subprocess_environment({
        "GIT_CONFIG_SYSTEM": os.devnull, "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0", "GIT_NO_LAZY_FETCH": "1",
        "GIT_NO_REPLACE_OBJECTS": "1", "GIT_OPTIONAL_LOCKS": "0",
    })
    argv = ("git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
            "-c", "protocol.allow=never", "-c", "protocol.file.allow=always",
            "-c", "submodule.recurse=false", "-C", str(root), *arguments)
    result = BoundedProcessRunner(max_output=65536, terminate_on_output_limit=True).run(
        argv, timeout=timeout, env=environment)
    if (result.returncode != 0 or result.termination_reason is not None
            or result.stdout_truncated or result.stderr_truncated):
        raise EndpointRefusal("host_source_unavailable", "local source Git operation did not complete")
    return result.stdout.strip()


def _artifact(checkout: Path, submission: str, artifact: dict) -> tuple[str, str]:
    from sandbox.hosting.recovery.models import validate_source_artifact

    try:
        checked = validate_source_artifact(artifact, submission)
    except (ValueError, TypeError):
        raise EndpointRefusal("host_source_invalid", "invalid submitted source artifact") from None
    revision = checked["revision"]
    prefix = checked["root_relative"]
    if _git(checkout, "rev-parse", "--show-toplevel") != str(checkout):
        raise EndpointRefusal("host_source_invalid", "source must name its exact Git checkout")
    selected = submission + ("^{tree}" if prefix == "." else ":" + prefix)
    if (_git(checkout, "cat-file", "-t", selected) != "tree"
            or _git(checkout, "cat-file", "-t", revision) != "commit"):
        raise EndpointRefusal("host_source_invalid", "submitted source object is unavailable")
    tree = _git(checkout, "rev-parse", "--verify", selected)
    if tree != _git(checkout, "rev-parse", "--verify", revision + "^{tree}"):
        raise EndpointRefusal("host_source_invalid", "source artifact does not match the submitted subtree")
    return revision, tree


@contextmanager
def _materialization_lock(target: Path):
    # Same lock name as registered-remote source publication on this host.
    lock = target.parent / materialization_lock_name(str(target))
    try:
        lock.mkdir(mode=0o700)
    except OSError:
        raise EndpointRefusal("host_source_busy", "source materialization is owned or unavailable") from None
    try:
        yield
    finally:
        try:
            lock.rmdir()
        except OSError:
            raise EndpointRefusal("host_source_busy", "source materialization ownership could not be released") from None


def publish_local_source(endpoint: OwnerLocal, project: str, checkout: Path,
                         submission: str, artifact: dict, *, authority: SourceAuthority,
                         create: bool = False) -> dict:
    """Publish an exact committed subtree; never adopt or reset an unknown tree.

    ``create`` is granted only by the target-incarnation owner during creation.
    Existing directories require both held source authority and a clean Git tree.
    No Git remote or SSH URL participates in this path.
    """
    if not isinstance(project, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", project):
        raise EndpointRefusal("host_source_invalid", "invalid hosting source project")
    if type(create) is not bool:
        raise EndpointRefusal("host_source_invalid", "invalid source creation authority")
    require_current(endpoint)
    authority.require_source(endpoint, project)
    checkout = Path(checkout).resolve(strict=True)
    revision, tree = _artifact(checkout, submission, artifact)
    parent = endpoint.home / "deploy-src"
    _directory(parent, endpoint.uid, create=True)
    parent = parent / "hosts"
    _directory(parent, endpoint.uid, create=True)
    target = parent / project
    with _materialization_lock(target):
        require_current(endpoint)
        authority.require_source(endpoint, project)
        if target.exists() or target.is_symlink():
            _directory(target, endpoint.uid)
            if create:
                raise EndpointRefusal("host_source_invalid", "source creation cannot adopt an existing directory")
            _directory(target / ".git", endpoint.uid)
            if (_git(target, "rev-parse", "--show-toplevel") != str(target)
                    or _git(target, "status", "--porcelain", "--untracked-files=all")):
                raise EndpointRefusal("host_source_invalid", "existing owned source tree is not clean")
        else:
            if not create:
                raise EndpointRefusal("host_source_unavailable", "owned source tree is missing")
            _directory(target, endpoint.uid, create=True)
            _git(target, "init", "--quiet")
        authority.require_source(endpoint, project)
        _git(target, "fetch", "--quiet", "--no-tags", "--no-recurse-submodules",
             "--", str(checkout), revision, timeout=300)
        if _git(target, "rev-parse", "--verify", revision + "^{tree}") != tree:
            raise EndpointRefusal("host_source_invalid", "copied source tree did not match its artifact")
        authority.require_source(endpoint, project)
        _git(target, "-c", "advice.detachedHead=false", "checkout", "--quiet", "--detach", revision,
             timeout=300)
        if (_git(target, "rev-parse", "HEAD") != revision
                or _git(target, "rev-parse", "HEAD^{tree}") != tree
                or _git(target, "status", "--porcelain", "--untracked-files=all")):
            raise EndpointRefusal("host_source_invalid", "published source identity or cleanliness is unproven")
        authority.require_source(endpoint, project)
    return {"revision": revision, "tree": tree, "project": project, "endpoint": endpoint.public()}
