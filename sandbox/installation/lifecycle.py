"""Read-only measurement of a root-owned immutable release.

The managed lifecycle effects (unit rendering, plan/apply, principal and host
operations) are deferred; see docs/plans/managed-installation-cutover.md.
"""
from __future__ import annotations

from pathlib import Path
import re
import stat

from sandbox.services.runtime_revision import runtime_revision
from .binding import InstallationBindingError, _read
from .paths import ManagedPaths


def refuse(code, message):
    raise InstallationBindingError(code, message)


def protected(path: Path, *, directory=False):
    try:
        info = path.lstat()
    except OSError:
        refuse('managed_path_unavailable', 'required managed path is unavailable')
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    if not kind(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
        refuse('managed_path_authority_invalid', 'managed executable or policy authority is invalid')
    return info


def release_descriptor(revision: str, paths=ManagedPaths()) -> dict:
    if not isinstance(revision, str) or not re.fullmatch(r'[0-9a-f]{24}', revision):
        refuse('managed_release_invalid', 'release revision must be 24 hexadecimal characters')
    root = paths.releases / revision
    for parent in reversed(root.parents):
        protected(parent, directory=True)
    protected(root, directory=True)
    descriptor = _read(root / 'release.json', 0, private=False)
    if (set(descriptor) != {'schema_version', 'runtime_revision', 'source_revision', 'bundle_digest'}
            or type(descriptor['schema_version']) is not int or descriptor['schema_version'] != 1
            or descriptor['runtime_revision'] != revision
            or not re.fullmatch(r'[0-9a-f]{40}', str(descriptor['source_revision']))
            or not re.fullmatch(r'[0-9a-f]{64}', str(descriptor['bundle_digest']))):
        refuse('managed_release_invalid', 'release descriptor is invalid')
    # Release may be read by all, but no service/job may replace any executable.
    for entry in root.rglob('*'):
        info = protected(entry, directory=entry.is_dir())
        if (stat.S_ISDIR(info.st_mode) and info.st_mode & 0o005 != 0o005
                or stat.S_ISREG(info.st_mode) and not info.st_mode & 0o004):
            refuse('managed_release_unreadable', 'immutable releases must be readable/searchable by the service')
    if not (root / 'sb').is_file() or not (root / '.cli-venv/bin/python').is_file():
        refuse('managed_release_unprepared', 'release must include prepared CLI and dependencies')
    if not (root / 'mcp/wp-server/.venv/bin/python').is_file():
        refuse('managed_release_unprepared', 'release must include prepared control dependencies')
    for executable in ('sb', '.cli-venv/bin/python', 'mcp/wp-server/.venv/bin/python'):
        if not (root / executable).stat().st_mode & 0o001:
            refuse('managed_release_unprepared', 'prepared service executables must be executable by the service')
    if runtime_revision(root) != revision:
        refuse('managed_release_invalid', 'actual source differs from release descriptor')
    return descriptor
