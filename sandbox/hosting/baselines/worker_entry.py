"""Private, fixed-scope image entrypoint for the offline baseline worker.

The installed launcher owns release, mount, target and gate authority and must
supervise the entire container lifetime. A valid frame grants no authority.
Descriptor helpers below support fixtures, never client-selected paths.
"""
from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass
import hashlib
import json
import math
import os
import re
import signal
import stat
import struct
import sys
import time

# -I ignores PYTHONPATH, user site packages and the script directory. The image
# has precisely this root-controlled package location, with a read-only rootfs.
if __name__ == "__main__":
    os.environ.clear()
    sys.path.insert(0, "/opt/sandbox")

from sandbox.hosting.baselines import BaselineError
from sandbox.hosting.baselines import worker

WORKER_SOURCE_FILES = tuple(sorted((
    "sandbox/__init__.py",
    "sandbox/hosting/__init__.py",
    "sandbox/hosting/names.py",
    "sandbox/hosting/baselines/__init__.py",
    "sandbox/hosting/baselines/models.py",
    "sandbox/hosting/baselines/worker.py",
    "sandbox/hosting/baselines/worker_entry.py",
)))
_SOURCE_DOMAIN = b"SBBASELINE-WORKER-SOURCE\x00v1\x00"
_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_READ = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
_HEX64 = re.compile(r"[0-9a-f]{64}\Z")
_HEX32 = re.compile(r"[0-9a-f]{32}\Z")
_MAX_FRAME = 16 << 10
_FIELDS = frozenset(("schema_version", "action", "expected_source_digest",
                     "request_nonce", "archive_owner_uid", "archive_sha256", "archive_bytes"))
_ERROR_CODES = frozenset((
    "baseline_worker_refused", "baseline_worker_protocol", "baseline_worker_source",
    "baseline_archive_invalid", "baseline_archive_io", "baseline_archive_limits",
    "baseline_archive_storage", "baseline_archive_changed", "baseline_archive_integrity",
    "baseline_archive_unsupported",
))


def _refuse(code="baseline_worker_refused"):
    raise BaselineError(code, "offline baseline worker refused") from None


def source_bundle_digest(files: dict[str, bytes]) -> str:
    """Canonical source bundle hash used by the trusted lifecycle builder."""
    if type(files) is not dict or set(files) != set(WORKER_SOURCE_FILES):
        _refuse("baseline_worker_source")
    digest = hashlib.sha256(_SOURCE_DOMAIN)
    for path in WORKER_SOURCE_FILES:
        content = files[path]
        if type(content) is not bytes:
            _refuse("baseline_worker_source")
        name = path.encode("utf-8")
        digest.update(struct.pack("!I", len(name)))
        digest.update(name)
        digest.update(struct.pack("!Q", len(content)))
        digest.update(content)
    return digest.hexdigest()


def _hex(value, pattern):
    return type(value) is str and pattern.fullmatch(value) is not None


@dataclass(frozen=True)
class WorkerFrame:
    schema_version: int
    action: str
    expected_source_digest: str
    request_nonce: str
    archive_owner_uid: int
    archive_sha256: str | None
    archive_bytes: int | None

    def __post_init__(self):
        if (type(self.schema_version) is not int or self.schema_version != 1
                or type(self.action) is not str or self.action not in {"capture", "inspect", "restore"}
                or not _hex(self.expected_source_digest, _HEX64)
                or not _hex(self.request_nonce, _HEX32)
                or type(self.archive_owner_uid) is not int
                or not 0 <= self.archive_owner_uid < (1 << 32) - 1):
            _refuse("baseline_worker_protocol")
        if self.action == "capture":
            if self.archive_sha256 is not None or self.archive_bytes is not None:
                _refuse("baseline_worker_protocol")
        elif (not _hex(self.archive_sha256, _HEX64)
              or type(self.archive_bytes) is not int
              or not 1 <= self.archive_bytes <= worker.ArchiveLimits().max_total_bytes):
            _refuse("baseline_worker_protocol")


def _pairs(items):
    result = {}
    for key, value in items:
        if key in result:
            _refuse("baseline_worker_protocol")
        result[key] = value
    return result


def _constant(_value):
    _refuse("baseline_worker_protocol")


def parse_frame(encoded: bytes) -> WorkerFrame:
    """Parse exactly one bounded, duplicate-free, closed private frame."""
    if type(encoded) is not bytes or not 1 <= len(encoded) <= _MAX_FRAME:
        _refuse("baseline_worker_protocol")
    try:
        value = json.loads(encoded.decode("utf-8"), object_pairs_hook=_pairs, parse_constant=_constant)
        if type(value) is not dict or set(value) != _FIELDS:
            _refuse("baseline_worker_protocol")
        return WorkerFrame(**value)
    except BaselineError:
        raise
    except (ValueError, TypeError, OverflowError, RecursionError):
        _refuse("baseline_worker_protocol")


def _private_directory(fd, owner_uid):
    info = os.fstat(fd)
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != owner_uid
            or stat.S_IMODE(info.st_mode) != 0o700):
        _refuse("baseline_archive_storage")
    return info


def verify_source_marker(marker_fd: int, expected: str):
    """Check an already-open immutable image marker before opening scope."""
    before = os.fstat(marker_fd)
    if (not _hex(expected, _HEX64) or not stat.S_ISREG(before.st_mode)
            or before.st_uid != 0 or before.st_nlink != 1
            or stat.S_IMODE(before.st_mode) != 0o444 or before.st_size != 65
            or os.pread(marker_fd, 66, 0) != expected.encode("ascii") + b"\n"
            or before != os.fstat(marker_fd)):
        _refuse("baseline_worker_source")


def execute_frame(frame: WorkerFrame, *, database_fd: int, wordpress_fd: int,
                  archive_bundle_fd: int, scratch_fd: int) -> dict:
    """Perform fixed operations on trusted descriptors, without mount authority.

    The image main verifies its source marker and opens only fixed scope paths
    before calling this function. Fixture callers supply their own descriptors.
    A failure preserves partial artifacts and requires the caller's fence.
    """
    if type(frame) is not WorkerFrame:
        _refuse("baseline_worker_protocol")
    frame.__post_init__()
    archive_dir = _private_directory(archive_bundle_fd, frame.archive_owner_uid)
    scratch_dir = _private_directory(scratch_fd, frame.archive_owner_uid)
    db, wp = os.fstat(database_fd), os.fstat(wordpress_fd)
    identities = {(item.st_dev, item.st_ino) for item in (archive_dir, scratch_dir, db, wp)}
    if not stat.S_ISDIR(db.st_mode) or not stat.S_ISDIR(wp.st_mode) or len(identities) != 4:
        _refuse("baseline_archive_storage")
    flags = _READ
    if frame.action == "capture":
        flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
    archive_fd = os.open("site.archive", flags, 0o600, dir_fd=archive_bundle_fd)
    try:
        if frame.action == "capture":
            # The server owner is derived by the trusted launcher. Preserve root
            # inside the worker for site numeric ownership, not archive ownership.
            os.fchown(archive_fd, frame.archive_owner_uid, -1)
            os.fchmod(archive_fd, 0o600)
            result = worker.capture(database_fd, wordpress_fd, archive_fd,
                                    archive_owner_uid=frame.archive_owner_uid)
        else:
            result = worker.inspect_archive(archive_fd, archive_owner_uid=frame.archive_owner_uid)
            if (result.archive_bytes != frame.archive_bytes
                    or result.archive_sha256 != frame.archive_sha256):
                _refuse("baseline_archive_integrity")
            if frame.action == "restore":
                result = worker.restore(database_fd, wordpress_fd, archive_fd,
                                        scratch_fd=scratch_fd, expected=result,
                                        archive_owner_uid=frame.archive_owner_uid,
                                        scratch_owner_uid=frame.archive_owner_uid)
        os.fsync(archive_fd)
        os.fsync(archive_bundle_fd)
        os.fsync(scratch_fd)
        return {"schema_version": 1, "ok": True, "action": frame.action,
                "request_nonce": frame.request_nonce, "archive_bytes": result.archive_bytes,
                "archive_sha256": result.archive_sha256}
    finally:
        os.close(archive_fd)


def _directory_component(stack, parent_fd, name, *, immutable=False):
    fd = os.open(name, _DIR, dir_fd=parent_fd)
    stack.callback(os.close, fd)
    info = os.fstat(fd)
    if (not stat.S_ISDIR(info.st_mode)
            or (immutable and (info.st_uid != 0 or stat.S_IMODE(info.st_mode) & 0o022))):
        _refuse("baseline_worker_source" if immutable else "baseline_archive_storage")
    return fd


def _fixed_execute(frame):
    if os.geteuid() != 0:
        _refuse("baseline_archive_storage")
    with ExitStack() as stack:
        root = os.open("/", _DIR)
        stack.callback(os.close, root)
        root_info = os.fstat(root)
        if root_info.st_uid != 0 or stat.S_IMODE(root_info.st_mode) & 0o022:
            _refuse("baseline_worker_source")
        opt = _directory_component(stack, root, "opt", immutable=True)
        image = _directory_component(stack, opt, "sandbox", immutable=True)
        marker = os.open("worker-source.sha256", _READ, dir_fd=image)
        stack.callback(os.close, marker)
        verify_source_marker(marker, frame.expected_source_digest)
        # No target scope is opened until root/image identity is checked.
        scope = _directory_component(stack, root, "scope", immutable=True)
        database = _directory_component(stack, scope, "database")
        wordpress = _directory_component(stack, scope, "wordpress")
        archive = _directory_component(stack, scope, "archive")
        scratch = _directory_component(stack, scope, "scratch")
        return execute_frame(frame, database_fd=database, wordpress_fd=wordpress,
                             archive_bundle_fd=archive, scratch_fd=scratch)


def _deadline_exit(_signum, _frame):
    # A controller lost after GO must not leave independent storage work alive.
    # The launcher still must confirm container cessation and retain fencing.
    os._exit(124)


def _handshake() -> str:
    """Fixed trusted argv and one-byte reads preserve the following JSON frame."""
    if len(sys.argv) != 3 or not _hex(sys.argv[1], _HEX32):
        _refuse("baseline_worker_protocol")
    try:
        deadline = float(sys.argv[2])
    except (ValueError, OverflowError):
        _refuse("baseline_worker_protocol")
    remaining = deadline - time.monotonic()
    if not math.isfinite(deadline) or not math.isfinite(remaining) or remaining <= 0:
        _refuse("baseline_worker_protocol")
    signal.signal(signal.SIGALRM, _deadline_exit)
    signal.setitimer(signal.ITIMER_REAL, remaining)
    nonce = sys.argv[1]
    sys.stdout.write("SB_READY_" + nonce + "\n")
    sys.stdout.flush()
    for expected in ("SB_GO_" + nonce + "\n").encode("ascii"):
        if os.read(sys.stdin.fileno(), 1) != bytes((expected,)):
            _refuse("baseline_worker_protocol")
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        _deadline_exit(None, None)
    signal.setitimer(signal.ITIMER_REAL, remaining)
    sys.stdout.write("SB_ACK_" + nonce + "\n")
    sys.stdout.flush()
    return nonce


def main() -> int:
    """Bounded handshake, one private frame and one closed result."""
    try:
        nonce = _handshake()
        frame = parse_frame(sys.stdin.buffer.read(_MAX_FRAME + 1))
        if frame.request_nonce != nonce:
            _refuse("baseline_worker_protocol")
        response = _fixed_execute(frame)
        status = 0
    except (Exception, KeyboardInterrupt) as error:
        code = error.code if type(error) is BaselineError and error.code in _ERROR_CODES else "baseline_worker_refused"
        response = {"schema_version": 1, "ok": False,
                    "error": {"code": code, "message": "offline baseline worker refused"}}
        status = 1
    try:
        sys.stdout.write(json.dumps(response, sort_keys=True, separators=(",", ":")) + "\n")
        sys.stdout.flush()
    except (OSError, ValueError):
        return 1
    return status


if __name__ == "__main__":
    raise SystemExit(main())
