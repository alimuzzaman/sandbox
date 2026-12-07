"""Fixed nonsecret source/manifest staging for the admitted owner writer.

The registered recipe supplies every path and byte pin. Provider values never
enter this module; 086's fixed consumers own their separate delivery boundary.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import secrets
import stat
import time

from sandbox.hosting.baselines import BaselineError
from sandbox.hosting.endpoints.source import _git, _directory, publish_local_source
from sandbox.hosting.owner_plans import PreparedOwnerTarget
from sandbox.hosting.owner_writer import RegisteredOwnerWriter


def _require(writer):
    if type(writer) is not RegisteredOwnerWriter:
        raise BaselineError('host_source_authority_unavailable', 'original owner source writer is required')
    writer.require_source(writer.target.owner, writer.target.project)


def publish_registered_source(writer):
    """Publish only the exact committed tree already measured by the resolver."""
    _require(writer)
    target = writer.target
    checkout, source = target.checkout_root, target.source_root
    relative = source.relative_to(checkout).as_posix()
    revision = writer.operation.source_revision
    if relative != '.':
        remaining = writer.operation.deadline_monotonic - time.monotonic()
        if remaining <= 0:
            raise BaselineError('host_source_authority_unavailable', 'original source deadline expired')
        # This is local Git object preparation, never a remote or mutable ref.
        output = _git(checkout, 'subtree', 'split', '--prefix=' + relative, revision,
                      timeout=min(120, remaining))
        revision = output.splitlines()[-1] if output else ''
        if re.fullmatch(r'[0-9a-f]{40}', revision) is None:
            raise BaselineError('host_source_artifact_invalid', 'registered subtree artifact is unavailable')
    _require(writer)
    artifact = {'schema_version': 1, 'kind': 'git_commit' if relative == '.' else 'git_subtree',
                'root_relative': relative, 'revision': revision}
    return publish_local_source(target.owner, target.project, checkout, writer.operation.source_revision,
        artifact, authority=writer, create=type(target) is PreparedOwnerTarget)


def stage_registered_manifest(writer):
    """Create the fixed named manifest after admitted claim; no path from wire."""
    _require(writer)
    target = writer.target
    if type(target) is not PreparedOwnerTarget:
        raise BaselineError('host_target_preparation_required', 'manifest staging requires retained preparation')
    recipe = target.plan.require_current()
    # This is a negative version guard. An older metadata port cannot cause a
    # fallback to a future nonexistent file or choose fresh bytes after admission.
    if not hasattr(recipe, 'manifest_bytes') or type(recipe.manifest_bytes) is not bytes:
        raise BaselineError('host_recipe_bytes_unavailable', 'pinned named manifest bytes are unavailable')
    body = recipe.manifest_bytes
    path = target.owner.home / 'runtime/stacks' / target.name / 'sandbox.hosting.yml'
    if (recipe.manifest_path != path or not 0 < len(body) <= 1 << 20
            or hashlib.sha256(body).hexdigest() != recipe.manifest_digest):
        raise BaselineError('host_recipe_manifest_changed', 'pinned named manifest changed')
    for directory in (target.owner.home / 'runtime', target.owner.home / 'runtime/stacks', path.parent):
        _require(writer)
        _directory(directory, target.owner.uid, create=True)
    parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    temporary = '.owner-manifest-' + secrets.token_hex(16)
    descriptor = None
    created = False
    try:
        try:
            existing = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        except FileNotFoundError:
            existing = None
        if existing is not None:
            try:
                info = os.fstat(existing)
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != target.owner.uid
                        or stat.S_IMODE(info.st_mode) & 0o022 or info.st_nlink != 1):
                    raise BaselineError('host_recipe_manifest_conflict', 'existing manifest is not owned')
                with os.fdopen(os.dup(existing), 'rb') as stream:
                    observed = stream.read((1 << 20) + 1)
                if observed != body:
                    raise BaselineError('host_recipe_manifest_conflict', 'existing manifest differs from the original intent')
            finally:
                os.close(existing)
            _require(writer)
            return {'manifest_digest': recipe.manifest_digest, 'created': False}
        _require(writer)
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                             0o600, dir_fd=parent)
        created = True
        with os.fdopen(os.dup(descriptor), 'wb') as stream:
            stream.write(body)
            stream.flush()
            os.fsync(stream.fileno())
        _require(writer)
        # link is create-only and cannot replace a concurrent or unknown file.
        os.link(temporary, path.name, src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False)
        os.unlink(temporary, dir_fd=parent)
        created = False
        os.fsync(parent)
        _require(writer)
        return {'manifest_digest': recipe.manifest_digest, 'created': True}
    finally:
        if descriptor is not None:
            os.close(descriptor)
        if created:
            try:
                os.unlink(temporary, dir_fd=parent)
            except FileNotFoundError:
                pass
        os.close(parent)
