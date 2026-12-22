"""Swap staged entries into a workspace so that a kill at any point can be undone.

Local files only: nothing here crosses the wire.
"""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import stat
from typing import Callable

from sandbox.workspaces.checkout import (
    MaterializationPlan, WorkspaceMaterializationError, _open_directory, _remove_entry,
    _workspace_identity,
)


def _is_directory(name: str, parent_fd: int) -> bool:
    return stat.S_ISDIR(os.stat(name, dir_fd=parent_fd, follow_symlinks=False).st_mode)


def _shared_directories(workspace_fd: int, staged_fd: int) -> list[str]:
    """Top-level directories on both sides: Compose may have them mounted, so they stay."""
    return [name for name in sorted(set(os.listdir(workspace_fd)) & set(os.listdir(staged_fd)))
            if _is_directory(name, workspace_fd) and _is_directory(name, staged_fd)]


@contextmanager
def _directories(name: str, *parents: int):
    descriptors: list[int] = []
    try:
        for parent in parents:
            descriptors.append(_open_directory(name, parent))
        yield descriptors
    finally:
        for descriptor in descriptors:
            os.close(descriptor)


def _swap_in(workspace_fd: int, staged_fd: int, saved_fd: int, shared: list[str], *,
             rename: Callable[..., object]) -> None:
    staged = [name for name in os.listdir(staged_fd) if name not in shared]
    for name in shared:
        os.mkdir(name, mode=0o700, dir_fd=saved_fd)
        with _directories(name, workspace_fd, staged_fd, saved_fd) as nested:
            _swap_in(*nested, [], rename=rename)
    for name in os.listdir(workspace_fd):
        if name not in shared:
            rename(name, name, src_dir_fd=workspace_fd, dst_dir_fd=saved_fd)
    for name in staged:
        rename(name, name, src_dir_fd=staged_fd, dst_dir_fd=workspace_fd)


def _put_back(workspace_fd: int, staged_fd: int, saved_fd: int, new: set[int]) -> None:
    """Undo ``_swap_in`` from any point, also from a kill inside this function.

    Entries are told apart by inode, never by name, and nothing is deleted.
    """
    for name in os.listdir(workspace_fd):
        if os.stat(name, dir_fd=workspace_fd, follow_symlinks=False).st_ino in new:
            os.rename(name, name, src_dir_fd=workspace_fd, dst_dir_fd=staged_fd)
    for name in os.listdir(saved_fd):
        if _entry_exists(name, workspace_fd):  # A shared directory: only its entries moved.
            with _directories(name, workspace_fd, staged_fd, saved_fd) as nested:
                _put_back(*nested, new)
            os.rmdir(name, dir_fd=saved_fd)
        else:
            os.rename(name, name, src_dir_fd=saved_fd, dst_dir_fd=workspace_fd)


def _entry_exists(name: str, parent_fd: int) -> bool:
    try:
        os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        return True
    except FileNotFoundError:
        return False


def _write_journal(name: str, parent_fd: int, inodes: list[int]) -> None:
    descriptor = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent_fd)
    with os.fdopen(descriptor, "w") as stream:
        json.dump(inodes, stream)
        stream.flush()
        os.fsync(stream.fileno())
    os.fsync(parent_fd)


def publish(staging_name: str, plan: MaterializationPlan, parent_fd: int, *,
             rename: Callable[..., object]) -> None:
    """Replace the workspace's entries with the staged ones, or leave them as they were.

    A new workspace is one rename. An existing directory and its top-level
    directories keep their inodes, so its entries move one by one. The journal
    names the new inodes and is there from before the first move until after the
    last: ``recover_publication`` undoes a publication that was killed between.
    """
    name = plan.workspace_path.name
    if _workspace_identity(parent_fd, name) != plan.workspace_identity_fs:
        raise WorkspaceMaterializationError(
            "workspace_identity_changed", "workspace path identity changed")
    if plan.workspace_identity_fs is None:
        rename(staging_name, name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
        return
    token = staging_name.rpartition("-")[2]
    saved_name, journal = f".{name}.previous-{token}", f".{name}.journal-{token}"
    os.mkdir(saved_name, mode=0o700, dir_fd=parent_fd)
    descriptors: list[int] = []
    try:
        for entry in (name, staging_name, saved_name):
            descriptors.append(_open_directory(entry, parent_fd))
        workspace_fd, staged_fd, saved_fd = descriptors
        shared = _shared_directories(workspace_fd, staged_fd)
        new = [entry.inode() for entry in os.scandir(staged_fd) if entry.name not in shared]
        for directory in shared:
            with _directories(directory, staged_fd) as (nested,):
                new += [entry.inode() for entry in os.scandir(nested)]
        _write_journal(journal, parent_fd, new)
        try:
            _swap_in(workspace_fd, staged_fd, saved_fd, shared, rename=rename)
            if _workspace_identity(parent_fd, name) != plan.workspace_identity_fs:
                raise WorkspaceMaterializationError(
                    "workspace_identity_changed", "workspace path identity changed")
        except Exception:
            try:
                _put_back(workspace_fd, staged_fd, saved_fd, set(new))
                os.unlink(journal, dir_fd=parent_fd)
            except Exception:
                raise WorkspaceMaterializationError(
                    "workspace_publication_indeterminate",
                    "workspace publication rollback is indeterminate",
                ) from None
            raise
        os.unlink(journal, dir_fd=parent_fd)  # Published.
    finally:
        for descriptor in descriptors:
            os.close(descriptor)
        if not _entry_exists(journal, parent_fd):
            _discard(parent_fd, saved_name)


def discard_staging(parent_fd: int, name: str, staging_name: str) -> None:
    """Remove a staging directory, unless a recovery still needs it."""
    if not _entry_exists(f".{name}.journal-{staging_name.rpartition('-')[2]}", parent_fd):
        _remove_entry(parent_fd, staging_name)


def _discard(parent_fd: int, name: str) -> None:
    try:
        _remove_entry(parent_fd, name)
    except OSError:
        pass  # A later recovery tries again.


_LEFTOVER = re.compile(r"\.(?P<workspace>.+)\.(?P<kind>staging|previous|journal)-(?P<token>[0-9a-f]{16})")


def publication_leftovers(parent_fd: int) -> dict[str, dict[str, list[str]]]:
    """``{workspace name: {kind: [token]}}`` of publications in progress or killed."""
    found: dict[str, dict[str, list[str]]] = {}
    for entry in os.listdir(parent_fd):
        match = _LEFTOVER.fullmatch(entry)
        if match:
            found.setdefault(match["workspace"], {}).setdefault(match["kind"], []).append(match["token"])
    return found


def recover_publication(parent_fd: int, name: str, leftovers: dict[str, list[str]]) -> None:
    """Finish what a killed publication of this workspace left; hold its admission guard."""
    for token in leftovers.get("journal", ()):
        journal = f".{name}.journal-{token}"
        descriptor = os.open(journal, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=parent_fd)
        with os.fdopen(descriptor) as stream:
            text = stream.read()
        # The journal was complete before the first move: a cut one means none was made.
        if text.endswith("]"):
            descriptors = []
            try:
                for entry in (name, f".{name}.staging-{token}", f".{name}.previous-{token}"):
                    descriptors.append(_open_directory(entry, parent_fd))
            except FileNotFoundError:
                pass  # Someone removed one: nothing to put back, the next publication replaces all.
            else:
                _put_back(*descriptors, set(json.loads(text)))
            finally:
                for descriptor in descriptors:
                    os.close(descriptor)
        os.unlink(journal, dir_fd=parent_fd)
    for kind in ("staging", "previous"):
        for token in leftovers.get(kind, ()):
            _discard(parent_fd, f".{name}.{kind}-{token}")


def recover_workspace(workspace: Path) -> None:
    parent_fd = os.open(workspace.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        recover_publication(parent_fd, workspace.name,
                            publication_leftovers(parent_fd).get(workspace.name, {}))
    finally:
        os.close(parent_fd)
