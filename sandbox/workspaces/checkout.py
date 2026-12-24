"""Safe workspace checkout materialization with private Git metadata."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import errno
import hashlib
import json
import os
import re
import shutil
import subprocess
import stat
import secrets
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable

from sandbox.workspaces.ownership import reclaim_ownership


_SAFE_LABEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
SOURCE_CONTENT_VERSION = 1
_SAFE_LOCK = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_LOOSE_OBJECT = re.compile(r"^[0-9a-f]{2}/[0-9a-f]{38}$")
_PACK_SUFFIXES = frozenset({".pack", ".idx", ".bitmap", ".rev"})
_FALLBACK_ERRNOS = frozenset(filter(None, (
    errno.EXDEV, getattr(errno, "EOPNOTSUPP", None),
    getattr(errno, "ENOTSUP", None), errno.EINVAL,
    getattr(errno, "ENOSYS", None), errno.EPERM, errno.EACCES,
)))


def materialization_lock_name(source_path: str | Path) -> str:
    """Return the one lock name shared by local and remote source mutation."""
    return ".sandbox-materialize-" + hashlib.sha256(
        str(source_path).encode()
    ).hexdigest()[:32] + ".lock"


class WorkspaceMaterializationError(RuntimeError):
    """Bounded checkout materialization failure."""

    def __init__(self, code: str, message: str,
                 detail: dict[str, object] | None = None) -> None:
        self.code = code
        self.detail = dict(detail or {})
        super().__init__(message)


# Finite causes of ``workspace_materialization_busy``. Only the first three
# are transient pre-acceptance conflicts a caller may wait out; an admitted job
# owning the checkout ends only when that job does.
BUSY_CHECKOUT_GUARD_HELD = "checkout_guard_held"
BUSY_ACTIVE_JOB_OWNS_WORKSPACE = "active_job_owns_workspace"
BUSY_MATERIALIZATION_LOCK_HELD = "materialization_lock_held"
BUSY_RESTORE_PUBLICATION_RACE = "restore_publication_race"
BUSY_CAUSES = frozenset({
    BUSY_CHECKOUT_GUARD_HELD, BUSY_ACTIVE_JOB_OWNS_WORKSPACE,
    BUSY_MATERIALIZATION_LOCK_HELD, BUSY_RESTORE_PUBLICATION_RACE,
})
TRANSIENT_BUSY_CAUSES = frozenset({
    BUSY_CHECKOUT_GUARD_HELD, BUSY_MATERIALIZATION_LOCK_HELD,
    BUSY_RESTORE_PUBLICATION_RACE,
})
_HOLDER_JOB_FIELD = "job_id"
_HOLDER_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,159}$")


def verified_holder_job_id(rows) -> str | None:
    """The first well-formed job id among registry admission rows, else None.

    The id is read from the job registry rows that prove the checkout is
    owned; nothing is synthesized when no row carries a valid id.
    """
    for row in rows or ():
        try:
            value = row[_HOLDER_JOB_FIELD]
        except (KeyError, IndexError, TypeError):
            continue
        if isinstance(value, str) and _HOLDER_ID.fullmatch(value):
            return value
    return None


def busy_detail(cause: str, *, holder_job_id: str | None = None,
                holder: str | None = None) -> dict[str, object]:
    """Structured detail for one busy refusal: its cause and verified holder.

    ``holder`` is the host reclaim guard's self-described holder ("held by
    checkout_reclaim pid=12345 for 12s"). It travels as ``reason``, a key this
    failure detail already carries (``_failure_detail``) and every controller
    already reads and renders after the cause, so the wire shape and control
    protocol are unchanged.
    """
    if cause not in BUSY_CAUSES:
        raise ValueError("unknown busy cause")
    detail: dict[str, object] = {"busy_cause": cause}
    if holder_job_id is not None:
        detail["holder_job_id"] = holder_job_id
    if holder:
        detail.update(reason=str(holder)[:200])
    return detail


def _failure_detail(exc: BaseException, stage: str,
                    roots: tuple[Path, ...]) -> dict[str, object]:
    """Describe an OS-level failure without echoing file contents.

    The entry is reported relative to the workspace parent so the caller can
    see which file blocked the step; the owner uid explains the common case of
    a container that wrote root-owned files into a bind-mounted workspace.
    """
    detail: dict[str, object] = {"stage": stage, "error_type": type(exc).__name__}
    source = exc
    if isinstance(exc, shutil.Error) and exc.args and isinstance(exc.args[0], list):
        first = exc.args[0][0] if exc.args[0] else None
        if isinstance(first, tuple) and len(first) == 3:
            detail["entry_count"] = len(exc.args[0])
            source = OSError(errno.EIO, str(first[2])[:200], str(first[0]))
    if isinstance(source, OSError):
        if source.errno is not None:
            detail["errno"] = errno.errorcode.get(source.errno, str(source.errno))
        if source.strerror:
            detail["reason"] = str(source.strerror)[:200]
        name = source.filename
        if isinstance(name, (str, bytes, os.PathLike)):
            candidate = Path(os.fsdecode(name))
            paths = ([candidate] if candidate.is_absolute()
                     else [root / candidate for root in roots])
            for path in paths:
                try:
                    observed = os.lstat(path)
                except OSError:
                    continue
                detail["owner_uid"] = observed.st_uid
                break
            parent = roots[0].parent if roots else None
            try:
                entry = (candidate.relative_to(parent) if candidate.is_absolute() and parent
                         else candidate)
            except ValueError:
                entry = Path(candidate.name)
            detail["entry"] = entry.as_posix()[:240]
    detail["process_uid"] = os.geteuid()
    owner = detail.get("owner_uid")
    if detail.get("errno") in {"EACCES", "EPERM"} and isinstance(owner, int) \
            and owner != os.geteuid():
        detail["next_step"] = (
            f"the entry is owned by uid {owner}, not the Sandbox user (uid "
            f"{os.geteuid()}); a container running as root most likely wrote "
            "it into the workspace. Sandbox retries once after an in-container "
            "ownership repair; if that did not clear it, remove it or chown it "
            "to the Sandbox user as root on that host, then retry.")
    elif detail.get("errno") in {"ENOSPC", "EDQUOT"}:
        detail["next_step"] = "free disk space on that host, then retry."
    else:
        detail["next_step"] = "retry once; if it fails again, file sb feedback with this detail."
    return detail


@dataclass(frozen=True)
class MaterializationPlan:
    source_path: Path
    workspace_path: Path
    source_identity: str | None
    workspace_label: str
    lock_key: str
    plain_copy: bool = False
    parent_identity: tuple[int, int] = (0, 0)
    source_identity_fs: tuple[int, int] = (0, 0)
    workspace_identity_fs: tuple[int, int] | None = None
    content_digest: str | None = None
    request_id: str | None = None
    project_identity: str | None = None
    source_commit: str | None = None


@dataclass(frozen=True)
class CheckoutMaterializationReceipt:
    schema: int
    workspace_path: str
    source_identity: str | None
    history_mode: str
    hardlinked_files: int
    copied_git_entries: int
    fallback_reason: str | None
    source_mutation_check: str
    lock: dict[str, object]

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def _absolute_unsymlinked(path: Path, label: str, *, must_exist: bool) -> Path:
    if not path.is_absolute():
        raise WorkspaceMaterializationError("workspace_path_invalid", f"{label} path must be absolute")
    if path.is_symlink():
        raise WorkspaceMaterializationError("workspace_path_unsafe", f"{label} path must not be a symlink")
    resolved = path.resolve(strict=False)
    if must_exist and not resolved.is_dir():
        raise WorkspaceMaterializationError("workspace_source_unavailable", "source path must be a directory")
    if path.exists() and not path.is_dir():
        raise WorkspaceMaterializationError("workspace_path_invalid", f"{label} path must be a directory")
    return resolved


def plan_materialization(source: Path | str, workspace: Path | str, *,
                         source_identity: str | None = None,
                         workspace_label: str = "workspace",
                         plain_copy: bool = False, content_digest: str | None = None,
                         request_id: str | None = None, project_identity: str | None = None,
                         source_commit: str | None = None) -> MaterializationPlan:
    """Validate a sibling checkout request without mutating either tree."""
    source_path = _absolute_unsymlinked(Path(source), "source", must_exist=True)
    workspace_path = _absolute_unsymlinked(Path(workspace), "workspace", must_exist=False)
    if source_path == workspace_path:
        raise WorkspaceMaterializationError("workspace_path_invalid", "source and workspace must differ")
    if source_path.parent != workspace_path.parent:
        raise WorkspaceMaterializationError("workspace_path_escape", "workspace must stay inside the source deployment boundary")
    if not isinstance(workspace_label, str) or not _SAFE_LABEL.fullmatch(workspace_label):
        raise WorkspaceMaterializationError("workspace_label_invalid", "workspace label is invalid")
    if source_identity is not None and (
        not isinstance(source_identity, str)
        or not re.fullmatch(r"sha256:[0-9a-f]{64}", source_identity)
    ):
        raise WorkspaceMaterializationError("source_identity_invalid", "source identity is invalid")
    key = materialization_lock_name(source_path).removeprefix(
        ".sandbox-materialize-"
    ).removesuffix(".lock")
    if not _SAFE_LOCK.fullmatch(key):
        raise WorkspaceMaterializationError("workspace_lock_invalid", "materialization lock key is invalid")
    if type(plain_copy) is not bool:
        raise WorkspaceMaterializationError("workspace_mode_invalid", "plain-copy mode must be boolean")
    if content_digest is not None and (not isinstance(content_digest, str)
            or re.fullmatch(r'sha256:[0-9a-f]{64}', content_digest) is None):
        raise WorkspaceMaterializationError('source_content_invalid', 'source content digest is invalid')
    if source_commit is not None and (not isinstance(source_commit, str)
            or re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', source_commit) is None):
        raise WorkspaceMaterializationError('source_content_invalid', 'source commit is invalid')
    parent_stat = os.stat(source_path.parent, follow_symlinks=False)
    source_stat = os.stat(source_path, follow_symlinks=False)
    workspace_stat = None
    try:
        observed = os.stat(workspace_path, follow_symlinks=False)
        if not stat.S_ISDIR(observed.st_mode):
            raise WorkspaceMaterializationError(
                "workspace_path_unsafe", "workspace path must remain a directory")
        workspace_stat = (observed.st_dev, observed.st_ino)
    except FileNotFoundError:
        pass
    return MaterializationPlan(
        source_path, workspace_path, source_identity, workspace_label, key,
        plain_copy, (parent_stat.st_dev, parent_stat.st_ino),
        (source_stat.st_dev, source_stat.st_ino), workspace_stat,
        content_digest, request_id, project_identity, source_commit,
    )


def _count_entries(root: Path) -> int:
    return sum(1 for path in root.rglob("*") if path.is_file() or path.is_symlink())


def _copy_worktree(source: Path, staging: Path) -> None:
    staging.mkdir(mode=0o700, exist_ok=True)
    for child in source.iterdir():
        if child.name == ".git":
            continue
        target = staging / child.name
        if child.is_symlink():
            target.symlink_to(os.readlink(child))
        elif child.is_dir():
            shutil.copytree(child, target, symlinks=True)
        else:
            shutil.copy2(child, target, follow_symlinks=False)


def _eligible_object(relative: Path) -> bool:
    value = relative.as_posix()
    return bool(_LOOSE_OBJECT.fullmatch(value)) or (
        len(relative.parts) == 2 and relative.parts[0] == "pack"
        and relative.suffix in _PACK_SUFFIXES
    )


def _copy_git_hardlinked(source_git: Path, target_git: Path,
                         link: Callable[[str, str], object]) -> tuple[int, int]:
    shutil.copytree(source_git, target_git, symlinks=True,
                    ignore=shutil.ignore_patterns("objects"))
    source_objects = source_git / "objects"
    target_objects = target_git / "objects"
    target_objects.mkdir()
    linked = 0
    copied = _count_entries(target_git)
    if not source_objects.is_dir() or source_objects.is_symlink():
        raise OSError(errno.EINVAL, "Git object directory is unavailable")
    for root, dirs, files in os.walk(source_objects, followlinks=False):
        root_path = Path(root)
        relative_root = root_path.relative_to(source_objects)
        destination_root = target_objects / relative_root
        destination_root.mkdir(parents=True, exist_ok=True)
        dirs[:] = [name for name in dirs if not (root_path / name).is_symlink()]
        for name in files:
            source_file = root_path / name
            destination = destination_root / name
            relative = source_file.relative_to(source_objects)
            if source_file.is_file() and not source_file.is_symlink() and _eligible_object(relative):
                link(str(source_file), str(destination))
                linked += 1
            else:
                shutil.copy2(source_file, destination, follow_symlinks=False)
                copied += 1
    return linked, copied


def _marker_git(source: Path, staging: Path, *, source_fd: int) -> tuple[int, str | None]:
    marker = source / ".git"
    try:
        text = marker.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        raise WorkspaceMaterializationError(
            "workspace_git_marker_invalid", "Git marker is unreadable") from None
    if len(text.encode("utf-8")) > 4096 or not re.fullmatch(r"gitdir: [^\r\n]+\r?\n?", text):
        raise WorkspaceMaterializationError(
            "workspace_git_marker_invalid", "Git marker is malformed")
    clone = staging.parent / (staging.name + ".clone")
    try:
        completed = subprocess.run(
            ["git", "clone", "--no-hardlinks", "--no-local", "--no-checkout",
             str(source), str(clone)], capture_output=True, text=True, timeout=60,
            pass_fds=(source_fd,),
        )
        if completed.returncode != 0 or not (clone / ".git").is_dir():
            raise OSError(errno.EACCES, "private Git administration copy failed")
        private_admin = staging / ".sandbox-git-admin"
        shutil.copytree(clone / ".git", private_admin, symlinks=True)
        (staging / ".git").write_text("gitdir: .sandbox-git-admin\n", encoding="utf-8")
        return _count_entries(private_admin) + 1, "git_marker_file"
    finally:
        shutil.rmtree(clone, ignore_errors=True)


def _identity(value: os.stat_result) -> tuple[int, int]:
    return value.st_dev, value.st_ino


def _reject_git_symlinks(git_path: Path) -> None:
    for root, directories, files in os.walk(git_path, followlinks=False):
        base = Path(root)
        for name in (*directories, *files):
            if stat.S_ISLNK(os.lstat(base / name).st_mode):
                raise WorkspaceMaterializationError(
                    "workspace_git_symlink_unsafe", "Git metadata contains a symlink")


def _workspace_identity(parent_fd: int, name: str) -> tuple[int, int] | None:
    try:
        observed = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if not stat.S_ISDIR(observed.st_mode):
        raise WorkspaceMaterializationError(
            "workspace_path_unsafe", "workspace path identity changed")
    return _identity(observed)


def _require_source_identity(parent_fd: int, plan: MaterializationPlan) -> None:
    if _workspace_identity(parent_fd, plan.source_path.name) != plan.source_identity_fs:
        raise WorkspaceMaterializationError(
            "workspace_identity_changed", "source identity changed")


def _open_directory(name: str, parent_fd: int) -> int:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    return os.open(name, flags, dir_fd=parent_fd)


def _remove_entry(parent_fd: int, name: str) -> None:
    observed = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    if stat.S_ISDIR(observed.st_mode):
        child_fd = _open_directory(name, parent_fd)
        try:
            for child in os.listdir(child_fd):
                _remove_entry(child_fd, child)
        finally:
            os.close(child_fd)
        os.rmdir(name, dir_fd=parent_fd)
    else:
        os.unlink(name, dir_fd=parent_fd)


@contextmanager
def _within(directory: str | None, *parents: int):
    """Descriptors of this directory in each parent, or of the parents themselves."""
    opened: list[int] = []
    try:
        if directory is not None:
            for parent in parents:
                opened.append(_open_directory(directory, parent))
        yield opened or parents
    finally:
        for descriptor in opened:
            os.close(descriptor)


def _publish(staging_name: str, plan: MaterializationPlan, parent_fd: int, *,
             rename: Callable[..., object]) -> None:
    """Publish; when files of another user are in the way, take them back and try once more.

    A refused publication has undone its moves, so the second one starts afresh.
    """
    try:
        _publish_once(staging_name, plan, parent_fd, rename=rename)
    except PermissionError:
        if (_workspace_identity(parent_fd, plan.workspace_path.name) != plan.workspace_identity_fs
                or not reclaim_ownership(plan.workspace_path)):
            raise
        _publish_once(staging_name, plan, parent_fd, rename=rename)
    # Whole again: this backup and those of killed publications are waste now.
    retire_backups(parent_fd, plan.workspace_path.name)
    remove_waste(parent_fd, plan.workspace_path.name, parent=plan.workspace_path.parent)


def _publish_once(staging_name: str, plan: MaterializationPlan, parent_fd: int, *,
                  rename: Callable[..., object]) -> None:
    """Replace every entry of the workspace, or undo exactly the moves that were made.

    The workspace and the top-level directories on both sides keep their inodes:
    Compose may have them mounted.
    """
    workspace_name = plan.workspace_path.name
    expected = plan.workspace_identity_fs
    if _workspace_identity(parent_fd, workspace_name) != expected:
        raise WorkspaceMaterializationError(
            "workspace_identity_changed", "workspace path identity changed")
    backup_name = f".{workspace_name}.backup-{secrets.token_hex(8)}"
    moves: list[tuple[str | None, str, int, int]] = []

    def move(directory: str | None, names: list[str] | None, source: int, target: int) -> None:
        with _within(directory, source, target) as (source_fd, target_fd):
            for name in os.listdir(source_fd) if names is None else names:
                rename(name, name, src_dir_fd=source_fd, dst_dir_fd=target_fd)
                moves.append((directory, name, source, target))

    def is_directory(name: str, parent: int) -> bool:
        return stat.S_ISDIR(os.stat(name, dir_fd=parent, follow_symlinks=False).st_mode)

    descriptors = [_open_directory(staging_name, parent_fd)]
    try:
        # Nothing below may fail for want of knowing what was there: read it all first.
        staging_fd = descriptors[0]
        staged = os.listdir(staging_fd)
        if expected is None:
            os.mkdir(workspace_name, mode=0o700, dir_fd=parent_fd)
            expected = _workspace_identity(parent_fd, workspace_name)
        workspace_fd = _open_directory(workspace_name, parent_fd)
        descriptors.append(workspace_fd)
        if _identity(os.fstat(workspace_fd)) != expected:
            raise WorkspaceMaterializationError(
                "workspace_identity_changed", "workspace path identity changed")
        original = os.listdir(workspace_fd)
        shared = [name for name in original if name in staged
                  and is_directory(name, workspace_fd) and is_directory(name, staging_fd)]
        os.mkdir(backup_name, mode=0o700, dir_fd=parent_fd)
        try:
            backup_fd = _open_directory(backup_name, parent_fd)
            descriptors.append(backup_fd)
            for name in shared:
                os.mkdir(name, mode=0o700, dir_fd=backup_fd)
                move(name, None, workspace_fd, backup_fd)
                move(name, None, staging_fd, workspace_fd)
            move(None, [name for name in original if name not in shared], workspace_fd, backup_fd)
            move(None, [name for name in staged if name not in shared], staging_fd, workspace_fd)
            if _workspace_identity(parent_fd, workspace_name) != expected:
                raise WorkspaceMaterializationError(
                    "workspace_identity_changed", "workspace path identity changed")
        except Exception:
            try:
                for directory, name, source, target in reversed(moves):
                    with _within(directory, target, source) as (target_fd, source_fd):
                        if name in os.listdir(source_fd):  # A container wrote it since: keep both.
                            raise FileExistsError(name)
                        os.rename(name, name, src_dir_fd=target_fd, dst_dir_fd=source_fd)
                with _within(backup_name, parent_fd) as (saved_fd,):
                    for name in os.listdir(saved_fd):
                        os.rmdir(name, dir_fd=saved_fd)
                os.rmdir(backup_name, dir_fd=parent_fd)
                if plan.workspace_identity_fs is None:
                    os.rmdir(workspace_name, dir_fd=parent_fd)
            except Exception:
                raise WorkspaceMaterializationError(
                    "workspace_publication_indeterminate",
                    "workspace publication rollback is indeterminate",
                ) from None
            raise
    finally:
        for descriptor in descriptors:
            os.close(descriptor)


def retire_backups(parent_fd: int, name: str) -> None:
    """Say that this workspace is whole, or gone; hold its admission guard.

    A backup directory exists from before the first entry of a publication moves
    until after the last. A killed publication leaves it, and ``verify_content``
    then refuses the workspace until a later one has replaced every entry.
    """
    for entry in os.listdir(parent_fd):
        if entry.startswith(f".{name}.backup-"):
            os.rename(entry, f".{name}.staging-{secrets.token_hex(8)}",
                      src_dir_fd=parent_fd, dst_dir_fd=parent_fd)


def remove_waste(parent_fd: int, name: str, *, parent: Path | None = None) -> None:
    """Delete this workspace's staging directories, never its backup; hold its guard.

    With ``parent``, the path of ``parent_fd``, files a container left there as
    another user are taken back first when they stop the deletion.
    """
    for entry in os.listdir(parent_fd):
        if entry.startswith(f".{name}.staging-"):
            try:
                try:
                    _remove_entry(parent_fd, entry)
                except PermissionError:
                    if parent is None or not reclaim_ownership(parent / entry, workspace=parent / name):
                        raise
                    _remove_entry(parent_fd, entry)
            except OSError:
                pass  # The next start tries again.


@contextmanager
def _checkout_admission(root):
    from sandbox.workspaces.content import checkout_guard, CheckoutAdmissionError
    try:
        with checkout_guard(root):
            yield
    except CheckoutAdmissionError as error:
        if error.code == 'checkout_admission_busy':
            holder = getattr(error, 'holder', None)
            raise WorkspaceMaterializationError(
                'workspace_materialization_busy',
                'workspace admission lock is unavailable' + (f' ({holder})' if holder else ''),
                busy_detail(BUSY_CHECKOUT_GUARD_HELD, holder=holder)) from None
        raise WorkspaceMaterializationError(
            'workspace_lock_unavailable', 'workspace admission lock is unavailable') from None


def materialize(plan: MaterializationPlan, *,
                link: Callable[[str, str], object] = os.link,
                publish_rename: Callable[..., object] = os.rename) -> CheckoutMaterializationReceipt:
    if type(plan) is not MaterializationPlan:
        raise WorkspaceMaterializationError('workspace_plan_invalid', 'materialization plan is invalid')
    from sandbox.workspaces.content import active_checkout_rows, managed_checkout_publication
    with _checkout_admission(plan.workspace_path):
        live = active_checkout_rows(plan.workspace_path, request_id=plan.request_id,
                                    project_identity=plan.project_identity)
        if live:
            if len(live) > 128:
                raise WorkspaceMaterializationError(
                    'workspace_materialization_busy', 'checkout admission inventory exceeds its bounded read',
                    busy_detail(BUSY_ACTIVE_JOB_OWNS_WORKSPACE,
                                holder_job_id=verified_holder_job_id(live)))
            for row in live:
                snapshot = json.loads(row['submission_json'])
                if (plan.request_id is not None and row['request_id'] == plan.request_id
                        and row['project_identity'] == plan.project_identity
                        and row['source_identity'] == plan.source_identity
                        and plan.content_digest is not None
                        and snapshot.get('source', {}).get('content_digest') == plan.content_digest):
                    # No new bytes/admission claimed. The actual job repository
                    # will verify the whole original request before replay.
                    return CheckoutMaterializationReceipt(1, str(plan.workspace_path), plan.source_identity,
                        'original-request-replay', 0, 0, None, 'original-request-replay-no-refresh',
                        {'key': plan.lock_key, 'acquired': False, 'released': True})
            raise WorkspaceMaterializationError(
                'workspace_materialization_busy', 'an admitted job still owns the checkout',
                busy_detail(BUSY_ACTIVE_JOB_OWNS_WORKSPACE,
                            holder_job_id=verified_holder_job_id(live)))
        with managed_checkout_publication(plan.workspace_path):
            return _materialize_locked(plan, link=link, publish_rename=publish_rename)


def _materialize_locked(plan: MaterializationPlan, *, link, publish_rename):
    """Materialize one validated checkout and return a bounded receipt."""
    if type(plan) is not MaterializationPlan:
        raise WorkspaceMaterializationError("workspace_plan_invalid", "materialization plan is invalid")
    canonical_key = materialization_lock_name(plan.source_path).removeprefix(
        ".sandbox-materialize-"
    ).removesuffix(".lock")
    if plan.lock_key != canonical_key:
        raise WorkspaceMaterializationError(
            "workspace_lock_invalid", "materialization lock identity is invalid")
    parent_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    lock_name = f".sandbox-materialize-{plan.lock_key}.lock"
    parent_fd = -1
    source_fd = -1
    lock_acquired = False
    try:
        try:
            parent_fd = os.open(plan.source_path.parent, parent_flags)
            if _identity(os.fstat(parent_fd)) != plan.parent_identity:
                raise WorkspaceMaterializationError(
                    "workspace_identity_changed", "deployment parent identity changed")
            source_fd = os.open(plan.source_path.name, parent_flags, dir_fd=parent_fd)
            if _identity(os.fstat(source_fd)) != plan.source_identity_fs:
                raise WorkspaceMaterializationError(
                    "workspace_identity_changed", "source identity changed")
        except WorkspaceMaterializationError:
            raise
        except OSError:
            raise WorkspaceMaterializationError(
                "workspace_source_unavailable",
                "workspace materialization source is unavailable",
            ) from None
        try:
            os.mkdir(lock_name, mode=0o700, dir_fd=parent_fd)
        except FileExistsError:
            raise WorkspaceMaterializationError(
                "workspace_materialization_busy",
                "source materialization lock is held",
                busy_detail(BUSY_MATERIALIZATION_LOCK_HELD),
            ) from None
        except OSError:
            raise WorkspaceMaterializationError(
                "workspace_lock_unavailable",
                "workspace materialization lock is unavailable",
            ) from None
        lock_acquired = True
    finally:
        if not lock_acquired:
            for descriptor in (source_fd, parent_fd):
                if descriptor >= 0:
                    try:
                        os.close(descriptor)
                    except OSError:
                        pass
    staging_name = f".{plan.workspace_path.name}.staging-{secrets.token_hex(8)}"
    staging = plan.workspace_path.parent / staging_name
    source_view = plan.source_path
    history_mode = "none"
    linked = 0
    copied = 0
    fallback_reason = None
    staging_created = False
    receipt_fields = None
    stage = "staging"
    try:
        try:
            os.mkdir(staging_name, mode=0o700, dir_fd=parent_fd)
            staging_created = True
        except OSError:
            raise WorkspaceMaterializationError(
                "workspace_staging_unavailable",
                "workspace staging directory is unavailable",
            ) from None
        # Publication and deletion remain descriptor-relative. macOS does not
        # support traversing a directory through /dev/fd, so copying uses the
        # plan-bound paths and rechecks both open descriptors before publication.
        _require_source_identity(parent_fd, plan)
        if plan.content_digest is not None:
            from sandbox.workspaces.content import verify_content
            try:
                verify_content(source_view, plan.content_digest, expected_commit=plan.source_commit)
            except ValueError:
                raise WorkspaceMaterializationError('source_content_changed', 'source bytes changed before copy') from None
        stage = "copy_worktree"
        _copy_worktree(source_view, staging)
        _require_source_identity(parent_fd, plan)
        stage = "copy_git_history"
        source_git = source_view / ".git"
        if source_git.is_dir() and not source_git.is_symlink():
            _reject_git_symlinks(source_git)
            if plan.plain_copy:
                shutil.copytree(source_git, staging / ".git", symlinks=True)
                history_mode, copied, fallback_reason = "copied", _count_entries(source_git), "unsupported"
            else:
                try:
                    linked, copied = _copy_git_hardlinked(source_git, staging / ".git", link)
                    history_mode = "hardlinked"
                except OSError as exc:
                    if exc.errno not in _FALLBACK_ERRNOS:
                        raise
                    shutil.rmtree(staging / ".git", ignore_errors=True)
                    shutil.copytree(source_git, staging / ".git", symlinks=True)
                    history_mode, linked, copied = "copied", 0, _count_entries(source_git)
                    fallback_reason = (
                        "cross_device" if exc.errno == errno.EXDEV else
                        "permission" if exc.errno in {errno.EPERM, errno.EACCES} else
                        "unsupported"
                    )
        elif source_git.is_file() and not source_git.is_symlink():
            copied, fallback_reason = _marker_git(source_view, staging, source_fd=source_fd)
            history_mode = "copied"
            private_admin = staging / ".sandbox-git-admin"
            if private_admin.is_dir():
                _reject_git_symlinks(private_admin)
        elif source_git.exists() or source_git.is_symlink():
            raise WorkspaceMaterializationError(
                "workspace_git_symlink_unsafe", "Git marker must not be a symlink")
        if _identity(os.fstat(source_fd)) != plan.source_identity_fs:
            raise WorkspaceMaterializationError("workspace_identity_changed", "source identity changed")
        _require_source_identity(parent_fd, plan)
        stage = "publish"
        if plan.content_digest is not None:
            try:
                verify_content(source_view, plan.content_digest, expected_commit=plan.source_commit)
                verify_content(staging, plan.content_digest, expected_commit=plan.source_commit)
            except ValueError:
                raise WorkspaceMaterializationError('source_content_changed', 'copied source bytes changed') from None
        _publish(staging_name, plan, parent_fd, rename=publish_rename)
        receipt_fields = (
            1, str(plan.workspace_path), plan.source_identity, history_mode,
            linked, copied, fallback_reason, "content-verified" if plan.content_digest else "not_run",
        )
    except WorkspaceMaterializationError:
        raise
    except (OSError, shutil.Error, subprocess.SubprocessError) as exc:
        roots = ((plan.workspace_path, plan.source_path) if stage == "publish"
                 else (plan.source_path, staging))
        detail = _failure_detail(exc, stage, roots)
        raise WorkspaceMaterializationError(
            "workspace_materialization_failed",
            f"workspace materialization failed during {stage}", detail,
        ) from None
    finally:
        active_exception = sys.exc_info()[0] is not None
        cleanup_failed = False
        try:
            if staging_created:
                _remove_entry(parent_fd, staging_name)
        except FileNotFoundError:
            pass
        except OSError:
            cleanup_failed = True
        lock_released = False
        try:
            os.rmdir(lock_name, dir_fd=parent_fd)
        except OSError:
            cleanup_failed = True
        else:
            lock_released = True
        for descriptor in (source_fd, parent_fd):
            try:
                os.close(descriptor)
            except OSError:
                cleanup_failed = True
        if cleanup_failed and not active_exception:
            code = (
                "workspace_lock_release_failed" if not lock_released
                else "workspace_cleanup_failed"
            )
            raise WorkspaceMaterializationError(
                code, "workspace materialization cleanup failed",
            ) from None
    if receipt_fields is None:
        raise WorkspaceMaterializationError(
            "workspace_materialization_failed", "workspace materialization failed")
    return CheckoutMaterializationReceipt(
        *receipt_fields,
        {"key": plan.lock_key, "acquired": True, "released": True},
    )


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("materialize", nargs="?")
    parser.add_argument("--source", required=True)
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--label", default="workspace")
    parser.add_argument("--source-identity")
    parser.add_argument('--source-content-digest')
    parser.add_argument('--request-id')
    parser.add_argument('--project-identity')
    parser.add_argument('--source-commit')
    args = parser.parse_args(argv)
    try:
        receipt = materialize(plan_materialization(
            args.source, args.workspace, workspace_label=args.label,
            source_identity=args.source_identity,
            content_digest=args.source_content_digest, request_id=args.request_id,
            project_identity=args.project_identity,
            source_commit=args.source_commit,
        ))
    except WorkspaceMaterializationError as exc:
        print(json.dumps({"ok": False, "code": exc.code, "error": str(exc),
                          **({"detail": exc.detail} if exc.detail else {})},
                         separators=(",", ":")))
        return 1
    print(json.dumps({"ok": True, "receipt": receipt.to_dict()}, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
