"""Private host-authoritative baseline documents, independent of remote aliases.

Only the gate writes authority.json. Archive workers receive already opened
private descriptors; public selectors never name a host file or directory.
"""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import ctypes
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat

from . import BaselineError
from .models import BaselineRequest
from sandbox.hosting.endpoints.authority import CanonicalTarget
from sandbox.hosting.endpoints.local import require_current
from sandbox.hosting.endpoints.models import OwnerLocal

MAX_DOCUMENT = 1 << 20
_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_READ = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC
_WRITE = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC


def _invalid(message: str):
    raise BaselineError("baseline_evidence_unavailable", message)


def _pairs(values):
    result = {}
    for key, value in values:
        if key in result:
            _invalid("duplicate document field")
        result[key] = value
    return result


def _private(fd: int, uid: int, *, directory: bool) -> None:
    observed = os.fstat(fd)
    valid_kind = stat.S_ISDIR(observed.st_mode) if directory else stat.S_ISREG(observed.st_mode)
    if (not valid_kind or observed.st_uid != uid
            or stat.S_IMODE(observed.st_mode) != (0o700 if directory else 0o600)
            or (not directory and observed.st_nlink != 1)):
        _invalid("baseline storage ownership or mode is unsafe")


def _rename_new(parent: int, temporary: str, name: str) -> None:
    """Linux atomic create-only rename; never manufacture a two-link inode."""
    library = ctypes.CDLL(None, use_errno=True)
    try:
        rename = library.renameat2
    except AttributeError:
        raise BaselineError("baseline_storage_unsupported", "atomic no-replace publication is unavailable") from None
    rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    rename.restype = ctypes.c_int
    if rename(parent, os.fsencode(temporary), parent, os.fsencode(name), 1) != 0:
        error = ctypes.get_errno()
        if error == errno.EEXIST:
            raise BaselineError("baseline_exists", "baseline names are create-only")
        if error in {errno.ENOSYS, errno.EINVAL, errno.ENOTSUP}:
            raise BaselineError("baseline_storage_unsupported", "atomic no-replace publication is unsupported")
        raise OSError(error, "baseline publication failed")


class BaselineRepository:
    def __init__(self, owner: OwnerLocal, target: CanonicalTarget, incarnation: str):
        if (target != CanonicalTarget.for_owner(owner, target.project, target.environment)
                or not isinstance(incarnation, str)
                or not re.fullmatch(r"i-[0-9a-f]{32}", incarnation)):
            _invalid("baseline repository target binding is invalid")
        self.owner, self.target, self.incarnation = owner, target, incarnation

    @property
    def root(self) -> Path:
        return self.owner.home / "runtime" / "hosting" / "baselines" / self.target.key / self.incarnation

    @contextmanager
    def directory(self, *, create: bool = False, _target_only: bool = False):
        require_current(self.owner)
        fd = os.open(self.owner.home, _DIRECTORY)
        try:
            # Existing runtime/hosting directories need not be owner-private;
            # the baseline namespace and every descendant must be exactly 0700.
            parts = ("runtime", "hosting", "baselines", self.target.key)
            if not _target_only:
                parts += (self.incarnation,)
            for index, name in enumerate(parts):
                if create:
                    try:
                        os.mkdir(name, 0o700, dir_fd=fd)
                        os.fsync(fd)
                    except FileExistsError:
                        pass
                child = os.open(name, _DIRECTORY, dir_fd=fd)
                observed = os.fstat(child)
                if (observed.st_uid != self.owner.uid
                        or stat.S_IMODE(observed.st_mode) & 0o022):
                    os.close(child)
                    _invalid("baseline parent ownership or mode is unsafe")
                if index >= 2:
                    try:
                        _private(child, self.owner.uid, directory=True)
                    except BaseException:
                        os.close(child)
                        raise
                os.close(fd)
                fd = child
            yield fd
        finally:
            os.close(fd)

    @contextmanager
    def writer(self):
        """Exclusive lifetime ownership for one gate process; never a TTL."""
        # One actor for the physical target, including across incarnation
        # namespaces. A second incarnation cannot run a parallel gate.
        with self.directory(create=True, _target_only=True) as parent:
            fd = os.open("gate.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC,
                         0o600, dir_fd=parent)
            try:
                _private(fd, self.owner.uid, directory=False)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise BaselineError("baseline_gate_busy", "another gate owns this target") from None
                yield
            finally:
                os.close(fd)

    def _read(self, name: str, *, _target_only: bool = False) -> dict | None:
        try:
            with self.directory(_target_only=_target_only) as parent:
                try:
                    fd = os.open(name, _READ, dir_fd=parent)
                except FileNotFoundError:
                    return None
                with os.fdopen(fd, "rb") as stream:
                    _private(stream.fileno(), self.owner.uid, directory=False)
                    body = stream.read(MAX_DOCUMENT + 1)
        except FileNotFoundError:
            return None
        if len(body) > MAX_DOCUMENT:
            _invalid("baseline document exceeds its limit")
        try:
            value = json.loads(body, object_pairs_hook=_pairs)
        except (ValueError, UnicodeError):
            _invalid("baseline document is malformed")
        if type(value) is not dict:
            _invalid("baseline document must be an object")
        return value

    def _publish(self, name: str, document: dict, *, immutable: bool, _target_only: bool = False) -> None:
        try:
            body = json.dumps(document, sort_keys=True, separators=(",", ":"),
                              allow_nan=False).encode() + b"\n"
        except (ValueError, TypeError):
            _invalid("baseline document cannot be serialized")
        if len(body) > MAX_DOCUMENT:
            _invalid("baseline document exceeds its limit")
        with self.directory(create=True, _target_only=_target_only) as parent:
            temporary = ".publish-" + secrets.token_hex(16)
            fd = os.open(temporary, _WRITE, 0o600, dir_fd=parent)
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(body)
                    stream.flush()
                    os.fsync(stream.fileno())
                if immutable:
                    _rename_new(parent, temporary, name)
                else:
                    # Validate a previous destination before replacing it.
                    try:
                        previous = os.open(name, _READ, dir_fd=parent)
                    except FileNotFoundError:
                        previous = None
                    if previous is not None:
                        try:
                            _private(previous, self.owner.uid, directory=False)
                        finally:
                            os.close(previous)
                    os.replace(temporary, name, src_dir_fd=parent, dst_dir_fd=parent)
                os.fsync(parent)
            finally:
                try:
                    os.unlink(temporary, dir_fd=parent)
                except FileNotFoundError:
                    pass

    def read_authority(self) -> dict | None:
        return self._read("authority.json")

    def commit_authority(self, document: dict) -> None:
        """Gate-only commit. Its caller holds publication exclusion through fsync."""
        self._publish("authority.json", document, immutable=False)

    def read_target(self) -> dict | None:
        return self._read("target.json", _target_only=True)

    def commit_target(self, document: dict) -> None:
        """Host apply publishes only under canonical operation/lease authority."""
        self._publish("target.json", document, immutable=False, _target_only=True)

    def _snapshot_name(self, snapshot: str) -> str:
        if not isinstance(snapshot, str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,47}", snapshot):
            raise BaselineError("baseline_request_invalid", "invalid baseline name")
        return "snapshot-" + snapshot + ".json"

    def snapshot(self, snapshot: str) -> dict | None:
        return self._read(self._snapshot_name(snapshot))

    def publish_snapshot(self, snapshot: str, document: dict) -> None:
        self._publish(self._snapshot_name(snapshot), document, immutable=True)

    def bundle_key(self, request: BaselineRequest) -> str:
        if (request.project != self.target.project or request.environment != self.target.environment
                or request.incarnation != self.incarnation):
            _invalid("archive request belongs to another target")
        return "bundle-" + hashlib.sha256(request.request_id.encode()).hexdigest()

    @contextmanager
    def bundle(self, key: str, *, create: bool = False):
        if not isinstance(key, str) or not re.fullmatch(r"bundle-[0-9a-f]{64}", key):
            _invalid("invalid private archive key")
        with self.directory(create=create) as parent:
            if create:
                # A partial prior bundle is never silently adopted or overwritten.
                os.mkdir(key, 0o700, dir_fd=parent)
                os.fsync(parent)
            fd = os.open(key, _DIRECTORY, dir_fd=parent)
            try:
                _private(fd, self.owner.uid, directory=True)
                yield fd
            finally:
                os.close(fd)
