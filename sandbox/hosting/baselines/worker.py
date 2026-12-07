"""Bounded offline storage copy, using trusted, already-open descriptors only.

The caller owns canonical gate authority, verified volume identity, stopped
writers, archive publication and private retention. This module proves none of
those prerequisites. Its manifest contains PRIVATE filenames and must never be
included in public operation evidence. No archive-selected host path is opened.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from functools import wraps
import hashlib
import json
import os
import re
import stat
import struct

from . import BaselineError
from .models import BASELINE_SCOPE

_MAGIC = b"SBBASELINE\x00\x01\n"
_HEADER = len(_MAGIC) + 8
_CHUNK = 1 << 20
_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_READ = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")


def _fail(code="baseline_archive_invalid"):
    # Never interpolate paths, archive bytes, or an operating-system exception.
    raise BaselineError(code, "offline baseline storage operation refused") from None


def _bounded_errors(function):
    @wraps(function)
    def wrapped(*args, **kwargs):
        try:
            return function(*args, **kwargs)
        except BaselineError:
            raise
        except (OSError, ValueError, TypeError, OverflowError, RecursionError):
            _fail("baseline_archive_io")
    return wrapped


@dataclass(frozen=True)
class ArchiveLimits:
    max_members: int = 100_000
    max_depth: int = 64
    max_file_bytes: int = 8 << 30
    max_total_bytes: int = 32 << 30
    max_manifest_bytes: int = 16 << 20

    def __post_init__(self):
        for value in (self.max_members, self.max_depth, self.max_file_bytes,
                      self.max_total_bytes, self.max_manifest_bytes):
            if type(value) is not int or not 1 <= value <= (1 << 63) - 1:
                _fail("baseline_archive_limits")
        # Recursion and metadata allocation have independent hard ceilings.
        if (self.max_depth > 128 or self.max_members > 1_000_000
                or self.max_manifest_bytes > 64 << 20):
            _fail("baseline_archive_limits")


@dataclass(frozen=True)
class ArchiveMember:
    path: str
    kind: str
    mode: int
    uid: int
    gid: int
    mtime_ns: int
    size: int
    sha256: str | None

    @_bounded_errors
    def __post_init__(self):
        _parts(self.path)
        if self.kind not in ("file", "directory"):
            _fail()
        if type(self.mode) is not int or not 0 <= self.mode <= 0o777:
            _fail()
        if any(type(x) is not int or not 0 <= x < (1 << 32) - 1
               for x in (self.uid, self.gid)):
            _fail()
        if type(self.mtime_ns) is not int or not 0 <= self.mtime_ns < (1 << 63):
            _fail()
        if type(self.size) is not int or self.size < 0:
            _fail()
        if self.kind == "directory":
            if self.size != 0 or self.sha256 is not None:
                _fail()
        elif not isinstance(self.sha256, str) or not _DIGEST.fullmatch(self.sha256):
            _fail()

    def _mapping(self):
        return {key: getattr(self, key) for key in self.__dataclass_fields__}


@dataclass(frozen=True)
class ArchiveManifest:
    """Private, immutable verified inventory; never a public evidence envelope."""
    members: tuple[ArchiveMember, ...]
    archive_bytes: int
    archive_sha256: str

    def __post_init__(self):
        if (type(self.members) is not tuple
                or any(type(x) is not ArchiveMember for x in self.members)
                or type(self.archive_bytes) is not int or self.archive_bytes < _HEADER
                or not isinstance(self.archive_sha256, str)
                or not _DIGEST.fullmatch(self.archive_sha256)):
            _fail()

    @property
    def scope(self):
        return BASELINE_SCOPE

    def as_mapping(self):
        """Private storage representation, including private member names."""
        return {"members": [item._mapping() for item in self.members],
                "archive_bytes": self.archive_bytes,
                "archive_sha256": self.archive_sha256}

    @classmethod
    @_bounded_errors
    def parse(cls, value, *, limits: ArchiveLimits = ArchiveLimits()):
        if type(limits) is not ArchiveLimits:
            _fail("baseline_archive_limits")
        if (type(value) is not dict
                or set(value) != {"members", "archive_bytes", "archive_sha256"}
                or type(value["members"]) is not list
                or len(value["members"]) > limits.max_members):
            _fail()
        members = []
        for item in value["members"]:
            if type(item) is not dict or set(item) != set(ArchiveMember.__dataclass_fields__):
                _fail()
            members.append(ArchiveMember(**item))
        _inventory_valid(members, limits)
        if type(value["archive_bytes"]) is not int or value["archive_bytes"] > limits.max_total_bytes:
            _fail("baseline_archive_limits")
        return cls(tuple(members), value["archive_bytes"], value["archive_sha256"])


def _parts(path):
    if not isinstance(path, str) or not path or len(path.encode("utf-8")) > 4096:
        _fail()
    parts = path.split("/")
    for part in parts:
        if (not part or part in (".", "..") or "\\" in part
                or len(part.encode("utf-8")) > 255
                or any(ord(c) < 32 or ord(c) == 127 for c in part)):
            _fail()
    if parts[0] not in BASELINE_SCOPE or (parts[0] == "wp-config.php" and len(parts) != 1):
        _fail()
    return parts


def _inventory_valid(members, limits, *, complete=True):
    if not (3 if complete else 1) <= len(members) <= limits.max_members:
        _fail("baseline_archive_limits")
    seen = {}
    total = 0
    previous = None
    for item in members:
        parts = _parts(item.path)
        order = (BASELINE_SCOPE.index(parts[0]), tuple(parts[1:]))
        if previous is not None and order <= previous:
            _fail()
        previous = order
        if len(parts) > limits.max_depth or item.path in seen:
            _fail()
        if len(parts) > 1:
            parent = seen.get("/".join(parts[:-1]))
            if parent is None or parent.kind != "directory":
                _fail()
        elif item.kind != ("file" if item.path == "wp-config.php" else "directory"):
            _fail()
        if item.size > limits.max_file_bytes:
            _fail("baseline_archive_limits")
        total += item.size
        if total > limits.max_total_bytes:
            _fail("baseline_archive_limits")
        seen[item.path] = item
    if complete and any(root not in seen for root in BASELINE_SCOPE):
        _fail()
    return total


def _owner_uid(value):
    if value is None:
        return os.geteuid()
    if type(value) is not int or not 0 <= value < (1 << 32) - 1:
        _fail("baseline_archive_storage")
    return value


def _regular(fd, *, private=False, anonymous=False, owner_uid=None):
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != (0 if anonymous else 1):
        _fail()
    if private and (info.st_uid != _owner_uid(owner_uid) or stat.S_IMODE(info.st_mode) != 0o600):
        _fail("baseline_archive_storage")
    return info


def _directory(fd):
    info = os.fstat(fd)
    if not stat.S_ISDIR(info.st_mode):
        _fail()
    return info


def _same(a, b):
    return (a.st_dev, a.st_ino, a.st_mode, a.st_uid, a.st_gid,
            a.st_size, a.st_mtime_ns, a.st_ctime_ns, a.st_nlink) == (
                b.st_dev, b.st_ino, b.st_mode, b.st_uid, b.st_gid,
                b.st_size, b.st_mtime_ns, b.st_ctime_ns, b.st_nlink)


@contextmanager
def _opened(parent, name, flags):
    fd = os.open(name, flags, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _parent(database_fd, wordpress_fd, path):
    parts = _parts(path)
    fd = os.dup(database_fd if parts[0] == "database" else wordpress_fd)
    walk = parts[1:-1] if parts[0] == "database" else parts[:-1]
    try:
        device = _directory(fd).st_dev
        for name in walk:
            child = os.open(name, _DIR, dir_fd=fd)
            try:
                if _directory(child).st_dev != device:
                    _fail()
            except BaseException:
                os.close(child)
                raise
            os.close(fd)
            fd = child
        yield fd, (None if path == "database" else parts[-1])
    finally:
        os.close(fd)


def _write(fd, body):
    view = memoryview(body)
    while view:
        count = os.write(fd, view)
        if count <= 0:
            _fail("baseline_archive_io")
        view = view[count:]


def _read(fd, offset, size):
    body = bytearray()
    while len(body) < size:
        chunk = os.pread(fd, min(_CHUNK, size - len(body)), offset + len(body))
        if not chunk:
            _fail()
        body.extend(chunk)
    return bytes(body)


def _file_hash(fd, size, *, output=None, offset=0):
    digest = hashlib.sha256()
    end = offset + size
    while offset < end:
        body = _read(fd, offset, min(_CHUNK, end - offset))
        digest.update(body)
        if output is not None:
            _write(output, body)
        offset += len(body)
    return digest.hexdigest()


def _scan(database_fd, wordpress_fd, limits, *, hash_contents=True, complete=True):
    if type(limits) is not ArchiveLimits:
        _fail("baseline_archive_limits")
    db, wp = _directory(database_fd), _directory(wordpress_fd)
    if (db.st_dev, db.st_ino) == (wp.st_dev, wp.st_ino):
        _fail()
    members = []
    total = 0

    def visit(fd, path, device):
        nonlocal total
        before = os.fstat(fd)
        isdir = stat.S_ISDIR(before.st_mode)
        if (before.st_dev != device or stat.S_IMODE(before.st_mode) & 0o7000
                or (not isdir and (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1))):
            _fail()
        if len(members) >= limits.max_members or len(_parts(path)) > limits.max_depth:
            _fail("baseline_archive_limits")
        size = 0 if isdir else before.st_size
        total += size
        if size > limits.max_file_bytes or total > limits.max_total_bytes:
            _fail("baseline_archive_limits")
        digest = None if isdir else (_file_hash(fd, size) if hash_contents else "0" * 64)
        members.append(ArchiveMember(path, "directory" if isdir else "file",
                                     stat.S_IMODE(before.st_mode), before.st_uid,
                                     before.st_gid, before.st_mtime_ns, size, digest))
        if isdir:
            names = []
            # Independent directory description avoids consuming caller offsets.
            with _opened(fd, ".", _DIR) as listing:
                with os.scandir(listing) as entries:
                    for entry in entries:
                        _parts(path + "/" + entry.name)
                        if len(names) + len(members) >= limits.max_members:
                            _fail("baseline_archive_limits")
                        names.append(entry.name)
            for name in sorted(names):
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                flags = _DIR if stat.S_ISDIR(info.st_mode) else _READ
                # Refuse special files before open, even with O_NONBLOCK.
                if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
                    _fail()
                with _opened(fd, name, flags) as child:
                    if not _same(info, os.fstat(child)):
                        _fail()
                    visit(child, path + "/" + name, device)
        if not _same(before, os.fstat(fd)):
            _fail("baseline_archive_changed")

    visit(database_fd, "database", db.st_dev)
    for name, flags in (("wp-content", _DIR), ("wp-config.php", _READ)):
        try:
            with _opened(wordpress_fd, name, flags) as child:
                visit(child, name, wp.st_dev)
        except FileNotFoundError:
            if complete:
                raise
    _inventory_valid(members, limits, complete=complete)
    return tuple(members)


def _pairs(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            _fail()
        value[key] = item
    return value


def _inspect(fd, limits, *, _anonymous=False, archive_owner_uid=None):
    if type(limits) is not ArchiveLimits:
        _fail("baseline_archive_limits")
    before = _regular(fd, private=True, anonymous=_anonymous, owner_uid=archive_owner_uid)
    if before.st_size < _HEADER or before.st_size > limits.max_total_bytes:
        _fail("baseline_archive_limits")
    header = _read(fd, 0, _HEADER)
    if header[:len(_MAGIC)] != _MAGIC:
        _fail()
    length = struct.unpack("!Q", header[len(_MAGIC):])[0]
    if not 1 <= length <= limits.max_manifest_bytes or _HEADER + length > before.st_size:
        _fail("baseline_archive_limits")
    encoded = _read(fd, _HEADER, length)
    value = json.loads(encoded, object_pairs_hook=_pairs)
    if (type(value) is not dict or set(value) != {"version", "members"}
            or type(value["version"]) is not int or value["version"] != 1
            or type(value["members"]) is not list
            or len(value["members"]) > limits.max_members):
        _fail()
    members = []
    for item in value["members"]:
        if type(item) is not dict or set(item) != set(ArchiveMember.__dataclass_fields__):
            _fail()
        members.append(ArchiveMember(**item))
    payload = _inventory_valid(members, limits)
    if _HEADER + length + payload != before.st_size:
        _fail()
    # Canonical bytes reject alternate encodings and nonfinite JSON extensions.
    if encoded != _encode(members):
        _fail()
    offset = _HEADER + length
    for item in members:
        if item.kind == "file":
            if _file_hash(fd, item.size, offset=offset) != item.sha256:
                _fail("baseline_archive_integrity")
            offset += item.size
    digest = _file_hash(fd, before.st_size)
    if not _same(before, os.fstat(fd)):
        _fail("baseline_archive_changed")
    return ArchiveManifest(tuple(members), before.st_size, digest)


def _encode(members):
    return json.dumps({"version": 1, "members": [item._mapping() for item in members]},
                      sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                      allow_nan=False).encode("ascii")


@_bounded_errors
def inspect_archive(archive_fd: int, *, limits: ArchiveLimits = ArchiveLimits(),
                    archive_owner_uid: int | None = None) -> ArchiveManifest:
    """Validate completely; a trusted launcher may name the private archive UID."""
    return _inspect(archive_fd, limits, archive_owner_uid=archive_owner_uid)


@_bounded_errors
def capture(database_fd: int, wordpress_fd: int, archive_fd: int, *,
            limits: ArchiveLimits = ArchiveLimits(),
            archive_owner_uid: int | None = None) -> ArchiveManifest:
    """Write a fresh private file owned by the trusted UID, defaulting to euid.

    Failed output must never be published. Ownership overrides do not grant
    source storage, mount, gate or publication authority.
    """
    if _regular(archive_fd, private=True, owner_uid=archive_owner_uid).st_size != 0:
        _fail("baseline_archive_storage")
    members = _scan(database_fd, wordpress_fd, limits)
    encoded = _encode(members)
    total = _HEADER + len(encoded) + sum(x.size for x in members)
    if len(encoded) > limits.max_manifest_bytes or total > limits.max_total_bytes:
        _fail("baseline_archive_limits")
    os.lseek(archive_fd, 0, os.SEEK_SET)
    _write(archive_fd, _MAGIC + struct.pack("!Q", len(encoded)) + encoded)
    for item in members:
        if item.kind != "file":
            continue
        with _parent(database_fd, wordpress_fd, item.path) as (parent, name):
            with _opened(parent, name, _READ) as source:
                info = _regular(source)
                if (info.st_size != item.size
                        or _file_hash(source, item.size, output=archive_fd) != item.sha256
                        or not _same(info, os.fstat(source))):
                    _fail("baseline_archive_changed")
    os.fsync(archive_fd)
    result = _inspect(archive_fd, limits, archive_owner_uid=archive_owner_uid)
    # Includes metadata, additions, deletions and replacements after initial scan.
    if result.members != _scan(database_fd, wordpress_fd, limits):
        _fail("baseline_archive_changed")
    return result


def _metadata(fd, item):
    info = os.fstat(fd)
    if (info.st_uid, info.st_gid) != (item.uid, item.gid):
        os.fchown(fd, item.uid, item.gid)
    os.fchmod(fd, item.mode)
    os.utime(fd, ns=(item.mtime_ns, item.mtime_ns))
    os.fsync(fd)


@_bounded_errors
def restore(database_fd: int, wordpress_fd: int, archive_fd: int, *,
            scratch_fd: int, expected: ArchiveManifest,
            limits: ArchiveLimits = ArchiveLimits(),
            archive_owner_uid: int | None = None,
            scratch_owner_uid: int | None = None) -> ArchiveManifest:
    """Verify private anonymous copy before effects, then replace only fixed scope.

    scratch_fd must be a trusted empty-working-area directory, owner-private and
    on a Linux filesystem supporting O_TMPFILE. No pathname to it is accepted.
    Every error after deletion starts requires the CALLER to retain its fence.
    Restored private manifests do not establish guard/readiness or login safety.
    Trusted UID overrides affect retained archive/scratch boundaries only;
    the anonymous copy must still belong to the effective worker UID.
    """
    if type(expected) is not ArchiveManifest:
        _fail()
    if type(limits) is not ArchiveLimits:
        _fail("baseline_archive_limits")
    work = _directory(scratch_fd)
    if work.st_uid != _owner_uid(scratch_owner_uid) or stat.S_IMODE(work.st_mode) != 0o700:
        _fail("baseline_archive_storage")
    if not hasattr(os, "O_TMPFILE"):
        _fail("baseline_archive_unsupported")
    source = _regular(archive_fd, private=True, owner_uid=archive_owner_uid)
    if source.st_size > limits.max_total_bytes:
        _fail("baseline_archive_limits")
    temporary = os.open(".", os.O_RDWR | os.O_TMPFILE | os.O_CLOEXEC,
                        0o600, dir_fd=scratch_fd)
    try:
        # This anonymous inode has no path or descriptor exposed to the caller.
        _file_hash(archive_fd, source.st_size, output=temporary)
        os.fsync(temporary)
        # Anonymous files have zero links; _inspect requires one for retained
        # archives, so its shared validator accepts this exact private inode.
        verified = _inspect_anonymous(temporary, limits)
        if verified != expected or not _same(source, os.fstat(archive_fd)):
            _fail("baseline_archive_integrity")
        current = _scan(database_fd, wordpress_fd, limits, hash_contents=False, complete=False)
        # No mutation has occurred before this point. Database root is retained.
        for item in reversed(current):
            if item.path == "database":
                continue
            with _parent(database_fd, wordpress_fd, item.path) as (parent, name):
                if item.kind == "directory":
                    os.rmdir(name, dir_fd=parent)
                else:
                    os.unlink(name, dir_fd=parent)
                os.fsync(parent)
        offset = _HEADER + len(_encode(verified.members))
        for item in verified.members:
            if item.path == "database":
                continue
            with _parent(database_fd, wordpress_fd, item.path) as (parent, name):
                if item.kind == "directory":
                    os.mkdir(name, 0o700, dir_fd=parent)
                else:
                    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
                    fd = os.open(name, flags, 0o600, dir_fd=parent)
                    try:
                        if _file_hash(temporary, item.size, output=fd, offset=offset) != item.sha256:
                            _fail("baseline_archive_integrity")
                        _metadata(fd, item)
                    finally:
                        os.close(fd)
                    offset += item.size
                os.fsync(parent)
        # Set directory metadata after descendants, so traversal remains possible
        # and child creation cannot change captured directory timestamps.
        for item in reversed(verified.members):
            if item.kind != "directory":
                continue
            if item.path == "database":
                _metadata(database_fd, item)
            else:
                with _parent(database_fd, wordpress_fd, item.path) as (parent, name):
                    with _opened(parent, name, _DIR) as fd:
                        _metadata(fd, item)
        if _scan(database_fd, wordpress_fd, limits) != verified.members:
            _fail("baseline_archive_integrity")
        return verified
    finally:
        os.close(temporary)


def _inspect_anonymous(fd, limits):
    """Validate an internal unlinked file with the same parser as retained data."""
    return _inspect(fd, limits, _anonymous=True)
