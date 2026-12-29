"""Which files of a local folder `sb run` sends: all that Git does not ignore, committed or not."""
from __future__ import annotations

import os
import re
import stat
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from sandbox.core._remote import git_environment
from sandbox.sync.policy import SyncPolicy

MAX_BYTES, MAX_FILES = 1024 ** 3, 200_000
# A new file with a name like ``auth.ts`` is code, not a credential.
_CODE = (".php", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".vue", ".css", ".scss", ".py", ".sh", ".md", ".html")
# Besides the names that `sb sync` holds back.
_LOGIN = re.compile(r"\.npmrc|auth\.json|[._]netrc|\.pypirc|.*service.?account.*\.json")
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


class SourceError(ValueError):
    pass


@dataclass
class Tree:
    root: Path
    name: str
    # path: [kind, executable, size, mtime, link target, ctime, inode]. As for Git, a file with the same size and
    # mtime but another ctime or inode has changed.
    files: dict[str, list] = field(default_factory=dict)
    left_out: list[str] = field(default_factory=list)


def _no_deadline(seconds: float) -> float:
    return seconds


def _git(root: Path, *args: str, limit: Callable[[float], float] = _no_deadline) -> bytes | None:
    try:
        done = subprocess.run(["git", "-C", str(root), "-c", "core.fsmonitor=false", *args], check=False,
                              env=git_environment(), stdin=subprocess.DEVNULL, capture_output=True,
                              timeout=limit(120))
    except FileNotFoundError:
        return None
    except subprocess.TimeoutExpired:
        limit(120)
        raise SourceError(f"Git did not answer for {root}") from None
    return done.stdout if done.returncode == 0 else None


def top(folder: Path, limit: Callable[[float], float] = _no_deadline) -> Path:
    """The Git worktree that holds ``folder``, or the folder itself."""
    if not folder.is_dir():
        raise SourceError(f"no such folder: {folder}")
    folder = folder.resolve()
    found = _git(folder, "rev-parse", "--show-toplevel", limit=limit)
    return Path(os.fsdecode(found.rstrip(b"\n"))) if found else folder


def project_name(root: Path, limit: Callable[[float], float] = _no_deadline) -> str:
    """The repository's own folder name, so that a worktree is ``xspeed`` too and ``../xspeed`` works."""
    common = _git(root, "rev-parse", "--path-format=absolute", "--git-common-dir", limit=limit)
    name = root.name
    if common:
        directory = Path(os.fsdecode(common.rstrip(b"\n")))
        if directory.name == ".git":
            name = directory.parent.name
    return re.sub(r"[^A-Za-z0-9._-]", "-", name).lstrip("._-")[:64] or "project"


def collect(folder: Path, name: str | None = None, *, limit: Callable[[float], float] = _no_deadline) -> Tree:
    root = top(folder, limit)
    if name is not None and not _NAME.fullmatch(name):
        raise SourceError(f"{name!r} is not a usable folder name")
    tree = Tree(root, name or project_name(root, limit))
    if _git(root, "rev-parse", "--git-dir", limit=limit):
        _add_repository(tree, "", limit)
    else:
        _add_folder(tree, limit)
    size = sum(entry[2] for entry in tree.files.values())
    if size > MAX_BYTES or len(tree.files) > MAX_FILES:
        raise SourceError(f"{root} has {len(tree.files)} files with {size // 1024 ** 2} MB to send, which is more "
                          "than sb run takes; add what is not needed to .gitignore")
    return tree


def reachable(root: Path, path: str, known: dict[str, bool] | None = None) -> bool:
    """Whether no folder on the way to ``path`` is a link. Git takes a file behind one as deleted."""
    parent = os.path.dirname(path)
    if not parent:
        return True
    if known is None or parent not in known:
        found = reachable(root, parent, known) and not os.path.islink(root / parent)
        if known is None:
            return found
        known[parent] = found
    return known[parent]


def open_inside(root: Path, path: str) -> int:
    """Open the file ``path`` for reading, without following a link anywhere below ``root``."""
    *folders, name = path.split("/")
    place = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for folder in folders:
            inner = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=place)
            os.close(place)
            place = inner
        return os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=place)
    finally:
        os.close(place)


def _add_repository(tree: Tree, prefix: str, limit: Callable[[float], float]) -> None:
    root = tree.root / prefix
    tracked = _git(root, "ls-files", "-z", "--cached", limit=limit)
    others = _git(root, "ls-files", "-z", "--others", "--exclude-standard", limit=limit)
    if tracked is None or others is None:
        raise SourceError(f"git could not list the files of {root}")
    known: dict[str, bool] = {}
    for listing, committed in ((tracked, True), (others, False)):
        for raw in dict.fromkeys(listing.split(b"\0")):
            limit(120)
            if not raw:
                continue
            path = prefix + os.fsdecode(raw)
            if not reachable(tree.root, path, known):
                continue
            if path.endswith("/"):  # A repository of its own that this one does not know.
                tree.left_out.append(path)
            elif committed and (tree.root / path).is_dir() and not (tree.root / path).is_symlink():
                if (tree.root / path / ".git").exists():  # A submodule.
                    _add_repository(tree, path + "/", limit)
            else:
                _add(tree, path, committed)


def _add_folder(tree: Tree, limit: Callable[[float], float]) -> None:
    for parent, folders, names in os.walk(tree.root):
        limit(120)
        folders[:] = [name for name in folders if name not in (".git", "node_modules")]
        base = os.path.relpath(parent, tree.root)
        links = [name for name in folders if os.path.islink(os.path.join(parent, name))]
        for name in names + links:
            limit(120)
            _add(tree, os.path.normpath(os.path.join(base, name)), False)


def _add(tree: Tree, path: str, committed: bool) -> None:
    if _secret(path, committed):
        tree.left_out.append(path)
        return
    try:
        info = os.lstat(tree.root / path)
        if stat.S_ISLNK(info.st_mode):
            tree.files[path] = ["link", False, 0, 0, os.readlink(tree.root / path), 0, 0]
        elif stat.S_ISREG(info.st_mode):
            tree.files[path] = ["file", bool(info.st_mode & 0o100), info.st_size, info.st_mtime_ns, None,
                                info.st_ctime_ns, info.st_ino]
    except (FileNotFoundError, NotADirectoryError):
        pass  # Deleted here, so it is deleted there.


def _secret(path: str, committed: bool) -> bool:
    parts = path.lower().split("/")
    if any(part.startswith(".env") and "example" not in part and "sample" not in part for part in parts):
        return True
    if committed or parts[-1].startswith(".env"):
        return False
    if _LOGIN.fullmatch(parts[-1]):
        return True
    if parts[-1].endswith(_CODE):
        return False
    try:
        return SyncPolicy().credential_name(path)
    except ValueError:
        return True
