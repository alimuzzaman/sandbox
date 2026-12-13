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
import json
import os
import re
import shutil
import sys
from pathlib import Path
from subprocess import DEVNULL, PIPE, SubprocessError, run

HASHED = (
    "CLAUDE.md", "VERSION", "bin", "config", "docker-compose.yml", "install.sh", "mcp",
    "package.json", "requirements-cli.txt", "sandbox", "sandbox.yml", "sandbox_core.py",
    "sb", "scripts", "skills", "tools", "uninstall.sh", "workflows",
)
# Shipped, but a change to these alone keeps the installed release: no installed
# command behaves differently. ``src`` is the source of the bundles in
# ``config``; ``tests`` only serve ``sb selftest``.
NOT_HASHED = (
    ".agents", ".ai", ".claude", ".dockerignore", ".github", ".gitignore", ".npmignore",
    ".python-version", "AGENTS.md", "CHANGELOG.md", "CONTEXT.md", "Makefile", "README.md",
    "TODO.md", "deploy", "docs", "memory", "packaging", "plugin-check-errors.png", "specs",
    "src", "test_all.py", "tests", "todo",
)
_GENERATED_DIRECTORIES = {".venv", ".cli-venv", "__pycache__", "node_modules"}
_GENERATED_FILE = re.compile(r"\._.*|\.DS_Store|.*\.pyc")
# ``sb skill`` writes to the running release. Its skills count as they were
# shipped, so editing one there does not make the runtime look replaced.
_EDITABLE = "skills"
# What a sealed release shipped: its files, and the digest of its skills. Files
# that appear later (a lock file, an ``.env``) are not part of the revision.
_SEAL = ".release-files.json"


def _walk(root: Path) -> list[str]:
    found = []
    for top in HASHED:
        path = root / top
        if path.is_symlink() or path.is_file():
            found.append(top)
            continue
        for directory, names, files in os.walk(path):
            here = Path(directory)
            names[:] = [name for name in names if name not in _GENERATED_DIRECTORIES]
            files += [name for name in names if (here / name).is_symlink()]
            found += [(here / name).relative_to(root).as_posix() for name in files
                      if not _GENERATED_FILE.fullmatch(name)]
    return found


def _tracked(root: Path) -> list[str] | None:
    """The files a checkout ships or would ship; None when git cannot say."""
    if not (root / ".git").exists():
        return None
    environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    try:
        listed = run(
            ["git", "-C", str(root), "-c", "core.fsmonitor=false", "ls-files", "-z", "--cached",
             "--others", "--exclude-standard", "--", *HASHED],
            stdin=DEVNULL, stdout=PIPE, stderr=DEVNULL,
            env=environment, timeout=30, check=False)
    except (OSError, SubprocessError):
        return None
    if listed.returncode:
        return None
    return [os.fsdecode(name) for name in set(listed.stdout.split(b"\0"))
            if name and not name.endswith(b"/") and not name.rsplit(b"/", 1)[-1].startswith(b"._")]


def _entry(root: Path, name: str) -> bytes:
    path = root / name
    try:
        if path.is_symlink():
            kind, content = b"l", os.fsencode(os.readlink(path))
        else:
            kind = b"x" if path.stat().st_mode & 0o100 else b"-"
            content = path.read_bytes()
    except (FileNotFoundError, NotADirectoryError, IsADirectoryError):
        kind, content = b"?", b""
    return kind + hashlib.sha256(content).digest()


def _digest(root: Path, names) -> str:
    digest = hashlib.sha256()
    for name in sorted(names):
        encoded = os.fsencode(name)
        digest.update(len(encoded).to_bytes(4, "big") + encoded + _entry(root, name))
    return digest.hexdigest()


def _is_skill(name: str) -> bool:
    return name.split("/")[0] == _EDITABLE


def _shipped(root: Path) -> tuple[list[str], str]:
    """The revision's files without the skills, and the digest of the skills."""
    try:
        sealed = json.loads((root / _SEAL).read_text())
        return sealed["files"], sealed["skills"]
    except (FileNotFoundError, ValueError, KeyError, TypeError):
        pass
    tracked = _tracked(root)
    names = _walk(root) if tracked is None else tracked
    return ([name for name in names if not _is_skill(name)],
            _digest(root, filter(_is_skill, names)))


def runtime_revision_sources(root: Path) -> tuple[Path, ...]:
    """Every shipped file the runtime revision covers."""
    root = Path(root)
    tracked = _tracked(root)
    return tuple(root / name for name in sorted(_walk(root) if tracked is None else tracked))


def runtime_revision(root: Path) -> str:
    """The revision of a checkout, a staged release or an installed release."""
    root = Path(root)
    names, skills = _shipped(root)
    return hashlib.sha256((_digest(root, names) + skills).encode()).hexdigest()[:24]


def seal(root: Path) -> str:
    """Check a freshly staged release, record what it ships, return its revision."""
    root = Path(root)
    unnamed = sorted({path.name for path in root.iterdir()} - {*HASHED, *NOT_HASHED})
    if unnamed:
        raise SystemExit("shipped but not named in the runtime revision: " + ", ".join(unnamed[:5]))
    names, skills = _shipped(root)
    (root / _SEAL).write_text(json.dumps({"files": sorted(names), "skills": skills}))
    return runtime_revision(root)


def repair(root: Path, staged: Path) -> str:
    """Put back each file of a release that no longer matches what it shipped."""
    root, staged = Path(root).resolve(), Path(staged)
    names = [*_shipped(staged)[0], _SEAL]
    for parent in sorted({(root / name).parent for name in names}):
        if parent.resolve() != parent:
            raise SystemExit(f"{parent.relative_to(root)} in the installed release is a link")
    fresh = {}
    try:
        for name in names:
            if _entry(root, name) == _entry(staged, name):
                continue
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            fresh[path] = path.with_name(f"{path.name}.release-repair-{os.getpid()}")
            shutil.copy2(staged / name, fresh[path], follow_symlinks=False)
        for path, copy in fresh.items():
            os.replace(copy, path)
    finally:
        for copy in fresh.values():
            if os.path.lexists(copy):
                copy.unlink()
    return runtime_revision(root)


if __name__ == "__main__":
    action, *paths = sys.argv[1:]
    print({"seal": seal, "show": runtime_revision, "repair": repair}[action](*map(Path, paths)))
