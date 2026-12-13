"""The runtime revision: one digest of everything a release ships and can run.

A release is the whole repository (``git archive``), installed side by side as
``releases/<runtime-revision>``. A revision that is already installed is reused,
so a shipped file missing from the digest never reaches the remote. Every
shipped top-level path is therefore named once below, in ``HASHED`` or in
``NOT_HASHED``, and ``seal`` refuses a staged release with a path in neither.

Standard library only: the remote runs this file alone, with ``python3 -I``.
"""
from __future__ import annotations

import hashlib
import os
import re
import sys
from pathlib import Path

HASHED = (
    "CLAUDE.md", "VERSION", "bin", "config", "docker-compose.yml", "install.sh", "mcp",
    "package.json", "requirements-cli.txt", "sandbox", "sandbox.yml", "sandbox_core.py",
    "sb", "scripts", "skills", "tools", "uninstall.sh", "workflows",
)
# Shipped, but never read by an installed runtime: a change to these alone keeps
# the installed release. ``src`` is the source of the bundles in ``config``.
NOT_HASHED = (
    ".agents", ".ai", ".claude", ".dockerignore", ".github", ".gitignore", ".npmignore",
    ".python-version", "AGENTS.md", "CHANGELOG.md", "CONTEXT.md", "Makefile", "README.md",
    "TODO.md", "deploy", "docs", "memory", "packaging", "plugin-check-errors.png", "specs",
    "src", "test_all.py", "tests", "todo",
)
_GENERATED_DIRECTORIES = {".venv", ".cli-venv", "__pycache__", "node_modules"}
_GENERATED_FILE = re.compile(r"\._.*|\.DS_Store|Thumbs\.db|.*\.(?:pyc|tmp|swp)")
# ``skill_write`` adds skills to the running release. Its skills count as they
# were shipped, so writing one does not make the runtime look replaced.
_EDITABLE = "skills"
_SEAL = ".release-skills"


def _files(root: Path, top: str) -> list[Path]:
    path = root / top
    if path.is_symlink() or path.is_file():
        return [path]
    found = []
    for directory, names, files in os.walk(path):
        here = Path(directory)
        names[:] = [name for name in names if name not in _GENERATED_DIRECTORIES]
        found += [here / name for name in names if (here / name).is_symlink()]
        found += [here / name for name in files if not _GENERATED_FILE.fullmatch(name)]
    return found


def _ordered(root: Path, tops) -> list[Path]:
    return sorted((path for top in tops for path in _files(root, top)),
                  key=lambda path: path.relative_to(root).as_posix())


def _digest(root: Path, paths):
    digest = hashlib.sha256()
    for path in paths:
        if path.is_symlink():
            kind, content = b"l", os.fsencode(os.readlink(path))
        else:
            kind = b"x" if path.stat().st_mode & 0o100 else b"-"
            content = path.read_bytes()
        relative = path.relative_to(root).as_posix().encode()
        digest.update(len(relative).to_bytes(4, "big") + relative + kind)
        digest.update(hashlib.sha256(content).digest())
    return digest


def runtime_revision_sources(root: Path) -> tuple[Path, ...]:
    """Every shipped file the runtime revision covers."""
    return tuple(_ordered(Path(root), HASHED))


def runtime_revision(root: Path) -> str:
    """The revision of a checkout, a staged release or an installed release."""
    root = Path(root)
    digest = _digest(root, _ordered(root, (top for top in HASHED if top != _EDITABLE)))
    try:
        editable = (root / _SEAL).read_text().strip()
    except FileNotFoundError:
        editable = _digest(root, _ordered(root, (_EDITABLE,))).hexdigest()
    digest.update(editable.encode())
    return digest.hexdigest()[:24]


def uncovered(root: Path) -> list[str]:
    """Shipped paths that are neither hashed nor named in ``NOT_HASHED``."""
    root = Path(root)
    hashed = set(runtime_revision_sources(root))
    missed = []
    for directory, names, files in os.walk(root):
        here = Path(directory)
        if here == root:
            names[:] = [name for name in names if name not in NOT_HASHED]
            files = [name for name in files if name not in NOT_HASHED]
        links = [name for name in names if (here / name).is_symlink()]
        missed += [path.relative_to(root).as_posix() for path in (here / n for n in files + links)
                   if path not in hashed]
    return sorted(missed)


def seal(root: Path) -> str:
    """Check a freshly staged release, record its shipped skills, return its revision."""
    root = Path(root)
    missed = uncovered(root)
    if missed:
        raise SystemExit("shipped but not in the runtime revision: " + ", ".join(missed[:5]))
    (root / _SEAL).write_text(_digest(root, _ordered(root, (_EDITABLE,))).hexdigest() + "\n")
    return runtime_revision(root)


if __name__ == "__main__":
    print({"seal": seal, "show": runtime_revision}[sys.argv[1]](Path(sys.argv[2])))
