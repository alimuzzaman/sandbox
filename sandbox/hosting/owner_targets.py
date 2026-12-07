"""Read-only runtime-neutral owner stack registration, never wire authority.

No WordPress service, baseline declaration, archive worker or guard is required.
Missing lifecycle identity/source metadata refuses; reads never initialize it.
The observed owner native lock is not an assertion of complete alias coverage.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import os
from pathlib import Path
import re
import stat
import time

from sandbox.core import _hosting
from sandbox.hosting import stack_registry, stack_template
from sandbox.hosting.endpoints.authority import CanonicalTarget
from sandbox.hosting.endpoints.local import owner_local, require_current as require_owner
from sandbox.hosting.endpoints.models import OwnerLocal, EndpointRefusal
from sandbox.hosting.endpoints.repository import owner_repository, owner_state_key
from sandbox.hosting.endpoints.source import _git
from sandbox.hosting.lifetime.hoststore import Store, StoreRefusal, compose_project_for
from sandbox.hosting.recovery.repository import RecoveryRepository

_KEY = object()


def _refuse(code='host_target_registration_unavailable'):
    raise EndpointRefusal(code, 'registered owner target metadata is unavailable')


def _safe(path, uid, *, directory):
    observed = path.lstat()
    if (observed.st_uid != uid or stat.S_IMODE(observed.st_mode) & 0o022
            or stat.S_ISLNK(observed.st_mode)
            or (directory and not stat.S_ISDIR(observed.st_mode))
            or (not directory and (not stat.S_ISREG(observed.st_mode) or observed.st_nlink != 1))):
        _refuse()


def _manifest(path, uid):
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        before = os.fstat(descriptor)
        if (not stat.S_ISREG(before.st_mode) or before.st_uid != uid or before.st_nlink != 1
                or stat.S_IMODE(before.st_mode) & 0o022 or not 0 < before.st_size <= 1 << 20):
            _refuse()
        with os.fdopen(os.dup(descriptor), 'rb') as stream:
            data = stream.read((1 << 20) + 1)
        after = os.fstat(descriptor)
        if (len(data) != before.st_size or (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
                != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)):
            _refuse()
        return hashlib.sha256(data).hexdigest()
    finally:
        os.close(descriptor)


@dataclass(frozen=True, repr=False)
class RegisteredOwnerTarget:
    owner: OwnerLocal
    canonical: CanonicalTarget
    name: str
    project: str
    environment: str
    copy_id: str
    incarnation: str
    source_commit: str
    source_root: Path
    checkout_root: Path
    manifest_path: Path
    manifest_digest: str
    source_tree: str
    owner_native_mutation: tuple[RecoveryRepository, str] = field(compare=False, repr=False)
    _key: object = field(repr=False)

    def __post_init__(self):
        if self._key is not _KEY:
            _refuse()

    @property
    def canonical_key(self):
        return self.canonical.key

    @property
    def source_revision(self):
        return self.source_commit

    def __reduce__(self):
        raise TypeError('registered owner target metadata is server-local')


def read_registered_owner_target(*, name: str) -> RegisteredOwnerTarget:
    """Only a recorded name selector; no client source/home/repository paths."""
    owner = owner_local()
    if type(name) is not str or re.fullmatch(r'[a-z0-9][a-z0-9-]{0,62}', name) is None:
        _refuse('host_target_invalid')
    try:
        for directory in (owner.home / 'runtime', stack_registry.stacks_dir(), stack_registry.stack_dir(name)):
            _safe(directory, owner.uid, directory=True)
        path = stack_registry.registry_path()
        _safe(path, owner.uid, directory=False)
        if stat.S_IMODE(path.lstat().st_mode) != 0o600:
            _refuse()
        registry = stack_registry.Registry(stack_registry.read(), path)
        record = registry.get_for_endpoint(owner, name)
        if (type(record) is not dict or record.get('owner_authority_digest') != owner.authority_digest
                or record.get('owner_revision') != owner.revision):
            _refuse()
        project, environment = record.get('project'), record.get('environment')
        canonical = CanonicalTarget.for_owner(owner, project, environment)
        lifetime = Store(owner.home).peek_owned(compose_project_for(project, environment),
                                               int(time.time()), uid=owner.uid)
        binding = lifetime.get('target_binding') or lifetime.get('baseline_binding')
        if (lifetime.get('state') != 'active' or type(binding) is not dict
                or type(binding.get('version')) is not int or binding['version'] != 1
                or type(binding.get('incarnation')) is not str
                or re.fullmatch(r'i-[0-9a-f]{32}', binding['incarnation']) is None
                or record.get('incarnation') != binding['incarnation']
                or type(record.get('copy_id')) is not str
                or re.fullmatch(r'[0-9a-f]{8}', record['copy_id']) is None
                or lifetime.get('copy_id') != record['copy_id'] or lifetime.get('slug') != name):
            _refuse('host_target_identity_unavailable')
        manifest = stack_registry.stack_dir(name) / stack_template.MANIFEST_NAME
        if record.get('manifest') != str(manifest):
            _refuse()
        _safe(manifest, owner.uid, directory=False)
        measured = _manifest(manifest, owner.uid)
        # Guard metadata-only use against the compatibility YAML auto-installer.
        try:
            import yaml  # noqa: F401
        except ImportError:
            _refuse('host_manifest_reader_unavailable')
        validated = _hosting.validate_manifest(manifest, environment)
        if validated.get('project') != project or _manifest(manifest, owner.uid) != measured:
            _refuse()
        source = Path(validated['project_root'])
        if not source.is_absolute() or source != source.resolve(strict=True):
            _refuse()
        _safe(source, owner.uid, directory=True)
        checkout = Path(_git(source, 'rev-parse', '--show-toplevel'))
        known_worktrees = record.get('worktrees')
        if (type(known_worktrees) is not list or str(checkout) not in known_worktrees
                or checkout != checkout.resolve(strict=True)
                or (source != checkout and checkout not in source.parents)):
            _refuse('host_source_registration_unavailable')
        _safe(checkout, owner.uid, directory=True)
        commit = (record.get('last_apply') or {}).get('commit') or record.get('commit')
        if (type(commit) is not str or re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', commit) is None
                or _git(source, 'rev-parse', 'HEAD') != commit
                or _git(checkout, 'status', '--porcelain', '--untracked-files=all')):
            _refuse('host_source_registration_unavailable')
        relative = source.relative_to(checkout).as_posix()
        tree = _git(checkout, 'rev-parse', '--verify', commit + ('^{tree}' if relative == '.' else ':' + relative))
        if re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', tree) is None:
            _refuse('host_source_registration_unavailable')
        require_owner(owner)
        return RegisteredOwnerTarget(owner, canonical, name, project, environment, record['copy_id'],
            binding['incarnation'], commit, source, checkout, manifest, measured, tree,
            (owner_repository(owner), owner_state_key(project, environment)), _KEY)
    except EndpointRefusal:
        raise
    except (OSError, ValueError, RuntimeError, StoreRefusal):
        _refuse()


def require_current(target: RegisteredOwnerTarget) -> RegisteredOwnerTarget:
    if type(target) is not RegisteredOwnerTarget or target._key is not _KEY:
        _refuse()
    current = read_registered_owner_target(name=target.name)
    if current != target:
        _refuse('host_target_registration_changed')
    return current
