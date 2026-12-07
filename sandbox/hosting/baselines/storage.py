"""Concrete isolated archive worker composition for installed owner handlers.

No factory is enabled publicly. Image authority comes from the registered
release verifier, mounts come from held private repository descriptors, and
every worker remains tracked until fresh Engine cessation. No image pull,
caller path, host command or credentials enter this port.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import stat
import tempfile
import time

from . import BaselineError
from .gate import BaselineGate
from .operations import OwnerJobOperation
from .release import VerifiedWorkerRelease
from .repository import BaselineRepository
from .targets import HostedSiteTarget
from .worker import inspect_archive
from .worker_entry import WORKER_SOURCE_FILES, source_bundle_digest
from .wordpress import ColdLayout

_KEY = object()


def _refuse(code="baseline_worker_unavailable"):
    raise BaselineError(code, "isolated baseline storage did not establish completion")


def installed_worker_source_digest(root: Path) -> str:
    """Read only the fixed packaged source set, never an operator-selected list."""
    contents = {}
    descriptors = []
    try:
        base = os.open(Path(root), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        descriptors.append(base)
        for name in WORKER_SOURCE_FILES:
            parent = os.dup(base)
            descriptors.append(parent)
            for part in Path(name).parts[:-1]:
                parent = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                                 dir_fd=parent)
                descriptors.append(parent)
            fd = os.open(Path(name).name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent)
            descriptors.append(fd)
            if not stat.S_ISREG(os.fstat(fd).st_mode) or os.fstat(fd).st_nlink != 1:
                _refuse()
            with os.fdopen(os.dup(fd), "rb") as handle:
                contents[name] = handle.read(1 << 20)
                if handle.read(1):
                    _refuse()
        return source_bundle_digest(contents)
    except (OSError, ValueError):
        _refuse()
    finally:
        for fd in reversed(descriptors):
            os.close(fd)


@dataclass(frozen=True, repr=False)
class WorkerMount:
    repository: BaselineRepository
    path: Path
    descriptor: int
    _identity: tuple[int, int]
    _key: object = field(repr=False)

    def __post_init__(self):
        if self._key is not _KEY:
            _refuse()

    @classmethod
    def from_repository_fd(cls, repository: BaselineRepository, descriptor: int):
        """Only already-open BaselineRepository.bundle descriptors enter here."""
        if type(repository) is not BaselineRepository or type(descriptor) is not int:
            _refuse()
        try:
            path = Path(os.readlink(f"/proc/self/fd/{descriptor}"))
            if path.parent != repository.root or not re.fullmatch(r"bundle-[0-9a-f]{64}", path.name):
                _refuse()
            observed = os.fstat(descriptor)
            held = os.dup(descriptor)
            try:
                result = cls(repository, path, held, (observed.st_dev, observed.st_ino), _KEY)
                result.require()
            except BaseException:
                os.close(held)
                raise
            return result
        except (OSError, ValueError):
            _refuse()

    def require(self):
        if self._key is not _KEY:
            _refuse()
        try:
            with self.repository.directory():
                current = os.fstat(self.descriptor)
                named = self.path.lstat()
                if (not stat.S_ISDIR(current.st_mode) or current.st_uid != self.repository.owner.uid
                        or stat.S_IMODE(current.st_mode) != 0o700
                        or (current.st_dev, current.st_ino) != self._identity
                        or not stat.S_ISDIR(named.st_mode) or (named.st_dev, named.st_ino) != self._identity
                        or named.st_uid != current.st_uid or stat.S_IMODE(named.st_mode) != 0o700):
                    _refuse()
        except OSError:
            _refuse()

    def close(self):
        os.close(self.descriptor)


class IsolatedStorageFactory:
    def __init__(self, repository: BaselineRepository, release: VerifiedWorkerRelease, engine,
                 gate: BaselineGate):
        if (type(release) is not VerifiedWorkerRelease or repository.owner != release._owner
                or engine.owner != repository.owner or engine.target != repository.target
                or gate.repository is not repository):
            _refuse()
        release.require()
        self.repository, self.release, self.engine, self.gate = repository, release, engine, gate

    def bind(self, operation: OwnerJobOperation, token: str, target: HostedSiteTarget):
        if (type(operation) is not OwnerJobOperation or operation.owner != self.repository.owner
                or operation.request.incarnation != self.repository.incarnation
                or (operation.request.project, operation.request.environment) !=
                   (self.repository.target.project, self.repository.target.environment)):
            _refuse()
        operation.require()
        self.release.require(effects=True)
        self.gate.require_quiesced(token)
        return WorkerStorageSession(self, operation, token, target)


class WorkerStorageSession:
    def __init__(self, factory, operation, token, target):
        self.factory, self.operation, self.token, self.target = factory, operation, token, target

    def _require(self, require_authority):
        self.operation.require()
        self.factory.release.require(effects=True)
        self.factory.gate.require_quiesced(self.token)
        require_authority()

    def _stopped(self, layout: ColdLayout, *, helper=None):
        engine = self.factory.engine
        rows = {identity: engine.container(identity) for _service, identity, _image in layout.services}
        if set(engine.containers()) != set(rows):
            _refuse("baseline_writer_busy")
        for _service, identity, image in layout.services:
            observed = rows[identity]
            state = observed["state"]
            if (observed["image"] != image or state.get("Running") is not False
                    or any(state.get(key) is not False for key in ("Paused", "Restarting", "Dead"))):
                _refuse("baseline_writer_busy")
        for volume, database in ((layout.wordpress_volume, False), (layout.database_volume, True)):
            expected = {identity for service, identity, _image in layout.services
                        if (service == self.target.capability.database_service) == database}
            if helper is not None:
                expected.add(helper)
            if set(engine.volume_users(volume)) != expected:
                _refuse("baseline_writer_busy")
        if helper is not None:
            engine.worker_container(helper)

    def _run(self, action, archive_fd, scratch_fd, layout, expected, require_authority):
        self._require(require_authority)
        self._stopped(layout)
        repository, engine, gate = self.factory.repository, self.factory.engine, self.factory.gate
        archive = WorkerMount.from_repository_fd(repository, archive_fd)
        scratch = None
        stream, helper, terminal = None, None, False
        try:
            scratch = WorkerMount.from_repository_fd(repository, scratch_fd)
            nonce = secrets.token_hex(16)
            frame = {"schema_version": 1, "action": action, "expected_source_digest": self.factory.release.descriptor.source_digest,
                     "request_nonce": nonce, "archive_owner_uid": repository.owner.uid,
                     "archive_bytes": None if expected is None else expected.archive_bytes,
                     "archive_sha256": None if expected is None else expected.archive_sha256}
            require = lambda: self._require(require_authority)
            helper = engine.create_worker(self.factory.release, layout, archive, scratch,
                action=action, nonce=nonce, deadline=self.operation.deadline_monotonic,
                request_id=self.operation.request.request_id, require_authority=require)
            gate.track_worker(self.token, helper)
            self._stopped(layout, helper=helper)
            stream = gate.dispatch_worker(self.token, helper, start=lambda identity, acknowledge:
                engine.start_worker(identity, acknowledge, require_authority=require))
            with tempfile.TemporaryFile() as data:
                data.write(json.dumps(frame, sort_keys=True, separators=(",", ":")).encode())
                data.seek(0)
                captured = stream.capture(data.fileno())
            require()
            observation = gate.inspect_worker_terminal(self.token, helper, inspect=engine.inspect_worker_terminal)
            stream.acknowledge_cessation(observation)
            terminal = True
            if (observation["ExitCode"] != 0 or captured.stdout_truncated or captured.stderr_truncated
                    or captured.stderr or len(captured.stdout) > 16384):
                _refuse()
            result = json.loads(captured.stdout, object_pairs_hook=_pairs)
            fields = {"schema_version", "ok", "action", "request_nonce", "archive_bytes", "archive_sha256"}
            if (type(result) is not dict or set(result) != fields or type(result["schema_version"]) is not int
                    or result["schema_version"] != 1 or result["ok"] is not True
                    or result["action"] != action or result["request_nonce"] != nonce
                    or type(result["archive_bytes"]) is not int or not 1 <= result["archive_bytes"] <= 32 << 30
                    or not isinstance(result["archive_sha256"], str)
                    or not re.fullmatch(r"[0-9a-f]{64}", result["archive_sha256"])):
                _refuse()
            return result
        except (OSError, ValueError, TypeError, RuntimeError):
            _refuse()
        finally:
            try:
                if stream is not None:
                    stream.close()
                if terminal:
                    self._require(require_authority)
                    engine.remove_worker(helper, require_authority=lambda: self._require(require_authority))
            finally:
                if scratch is not None:
                    scratch.close()
                archive.close()

    def _manifest(self, descriptor):
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC
        fd = os.open("site.archive", flags, dir_fd=descriptor)
        try:
            return inspect_archive(fd)
        finally:
            os.close(fd)

    def capture(self, bundle_fd, layout, *, require_authority):
        result = self._run("capture", bundle_fd, bundle_fd, layout, None, require_authority)
        self._require(require_authority)
        manifest = self._manifest(bundle_fd)
        if (manifest.archive_bytes, manifest.archive_sha256) != (result["archive_bytes"], result["archive_sha256"]):
            _refuse("baseline_invalid")
        return manifest

    def inspect(self, bundle_fd, layout, *, require_authority):
        self._require(require_authority)
        manifest = self._manifest(bundle_fd)
        self._require(require_authority)
        return manifest

    def restore(self, bundle_fd, layout, expected, *, require_authority):
        # A fresh request-owned scratch bundle is selected by the host repository.
        with self.factory.repository.bundle(self.factory.repository.bundle_key(self.operation.request)) as scratch:
            result = self._run("restore", bundle_fd, scratch, layout, expected, require_authority)
        if (result["archive_bytes"], result["archive_sha256"]) != (expected.archive_bytes, expected.archive_sha256):
            _refuse("baseline_invalid")

    def ready(self, target, layout, *, require_authority):
        if target.as_mapping() != self.target.as_mapping():
            _refuse()
        self._require(require_authority)
        timeout = min(5.0, self.operation.deadline_monotonic - time.monotonic())
        if timeout <= 0:
            _refuse()
        connection = http.client.HTTPConnection("127.0.0.1", target.loopback_port, timeout=timeout)
        try:
            connection.request("GET", target.health_path,
                               headers={"Host": target.hostnames[0], "Connection": "close"})
            response = connection.getresponse()
            try:
                ready = response.status in target.health_statuses
            finally:
                response.close()
        except (OSError, http.client.HTTPException):
            ready = False
        finally:
            connection.close()
        self._require(require_authority)
        return ready


def _pairs(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            _refuse()
        value[key] = item
    return value
