"""Generic v2 archive blob analysis and remote content-addressed blob cache.

Controller helpers inspect a local v2 ``docker image save`` archive without
modifying it, emitting contiguous assembly segments combining cached remote
blobs (referenced by SHA-256 digest) with literal tar framing and missing blobs.
Remote helper programs run inline via ``python3 -c`` under existing fences
and verify every byte by SHA-256 while maintaining bounded private caches.
"""
from __future__ import annotations

import hashlib
import inspect
import re
import tarfile
from pathlib import Path

from sandbox.hosting import local_images

BLOB_CACHE_MIN_BYTES = 65536
BLOB_CACHE_TTL_SECONDS = 14 * 86400
BLOB_CACHE_KEEP_RECEIPTS_PER_TARGET = 2
BLOB_CACHE_MAX_BYTES = 4 * 1024**3
MAX_BLOBS_PER_BUNDLE = 4096
MAX_ASSEMBLY_SEGMENTS = 16384
DELTA_MIN_CONTROL_PROTOCOL = 34

_BLOB_MEMBER_RE = re.compile(r"blobs/sha256/([0-9a-f]{64})\Z")


def target_key(project: str, environment: str) -> str:
    """Return a fixed-width key isolating cached receipt pins per target."""
    return hashlib.sha256(f"{project}\0{environment}".encode("utf-8")).hexdigest()


def analyze_bundle(archive: Path, *, min_blob_bytes: int | None = None) -> dict:
    """Scan a v2 OCI save archive and hash its cacheable ``blobs/sha256/*`` spans."""
    threshold = BLOB_CACHE_MIN_BYTES if min_blob_bytes is None else min_blob_bytes
    if type(threshold) is not int or threshold < 0:
        raise ValueError("invalid min_blob_bytes")
    archive = Path(archive)
    try:
        archive_bytes = archive.stat().st_size
    except OSError as exc:
        raise local_images.LocalImageError(
            "local_images_archive_unavailable",
            f"saved bundle archive is unavailable ({type(exc).__name__})",
        ) from None
    if not 0 < archive_bytes <= local_images.MAX_BUNDLE_BYTES:
        raise local_images.LocalImageError(
            "local_images_archive_invalid",
            "saved bundle archive size is out of bounds",
        )

    candidates: list[dict] = []
    try:
        with tarfile.open(archive, "r:") as tar:
            count = 0
            for member in tar:
                count += 1
                if count > 100000:
                    raise local_images.LocalImageError(
                        "local_images_archive_invalid",
                        "saved bundle archive exceeds member limit",
                    )
                if not member.isfile():
                    continue
                match = _BLOB_MEMBER_RE.fullmatch(member.name)
                if match is None or member.size < threshold or member.size <= 0:
                    continue
                if len(candidates) >= MAX_BLOBS_PER_BUNDLE:
                    raise local_images.LocalImageError(
                        "local_images_archive_invalid",
                        "saved bundle archive exceeds blob limit",
                    )
                if member.offset_data < 0 or member.offset_data + member.size > archive_bytes:
                    raise local_images.LocalImageError(
                        "local_images_archive_invalid",
                        "saved bundle archive member bounds exceed archive",
                    )
                candidates.append({
                    "digest": "sha256:" + match.group(1),
                    "offset": member.offset_data,
                    "bytes": member.size,
                })
    except local_images.LocalImageError:
        raise
    except (OSError, tarfile.TarError, EOFError, ValueError) as exc:
        raise local_images.LocalImageError(
            "local_images_archive_invalid",
            f"saved bundle archive is unreadable ({type(exc).__name__})",
        ) from None

    candidates.sort(key=lambda item: item["offset"])
    for idx in range(1, len(candidates)):
        prev = candidates[idx - 1]
        if candidates[idx]["offset"] < prev["offset"] + prev["bytes"]:
            raise local_images.LocalImageError(
                "local_images_archive_invalid",
                "saved bundle archive contains overlapping members",
            )

    whole_digest = hashlib.sha256()
    blob_idx = 0
    blob_digest = hashlib.sha256() if candidates else None
    blob_remaining = candidates[0]["bytes"] if candidates else 0
    cursor = 0

    with archive.open("rb") as handle:
        while True:
            chunk = handle.read(1 << 20)
            if not chunk:
                break
            whole_digest.update(chunk)
            chunk_len = len(chunk)
            chunk_pos = 0
            while chunk_pos < chunk_len:
                if blob_idx >= len(candidates):
                    chunk_pos = chunk_len
                    break
                cur_blob = candidates[blob_idx]
                file_pos = cursor + chunk_pos
                blob_end = cur_blob["offset"] + cur_blob["bytes"]
                if file_pos < cur_blob["offset"]:
                    skip = min(chunk_len - chunk_pos, cur_blob["offset"] - file_pos)
                    chunk_pos += skip
                    continue
                if file_pos < blob_end:
                    take = min(chunk_len - chunk_pos, blob_end - file_pos, blob_remaining)
                    assert blob_digest is not None
                    blob_digest.update(chunk[chunk_pos : chunk_pos + take])
                    chunk_pos += take
                    blob_remaining -= take
                    if blob_remaining == 0:
                        if "sha256:" + blob_digest.hexdigest() != cur_blob["digest"]:
                            raise local_images.LocalImageError(
                                "local_images_archive_invalid",
                                "blob payload does not match content-addressed path digest",
                            )
                        blob_idx += 1
                        if blob_idx < len(candidates):
                            blob_digest = hashlib.sha256()
                            blob_remaining = candidates[blob_idx]["bytes"]
            cursor += chunk_len

    if cursor != archive_bytes or blob_idx != len(candidates):
        raise local_images.LocalImageError(
            "local_images_archive_invalid",
            "saved bundle archive truncated while hashing blobs",
        )

    return {
        "archive_bytes": archive_bytes,
        "archive_sha256": "sha256:" + whole_digest.hexdigest(),
        "blobs": candidates,
    }


def build_delta_plan(analysis: dict, remote_present: set[str]) -> dict:
    """Build contiguous tar reassembly segments and sparse upload byte ranges."""
    archive_bytes = analysis["archive_bytes"]
    blobs = sorted(analysis["blobs"], key=lambda item: item["offset"])
    segments: list[dict] = []
    raw_ranges: list[tuple[int, int]] = []
    cursor = 0
    cached_blobs = 0
    cached_bytes = 0
    upload_blobs = 0
    upload_blob_bytes = 0
    all_blob_digests: list[str] = []
    seen_digests: set[str] = set()

    for blob in blobs:
        offset = blob["offset"]
        size = blob["bytes"]
        digest = blob["digest"]
        if digest not in seen_digests:
            seen_digests.add(digest)
            all_blob_digests.append(digest)
        if offset > cursor:
            gap = offset - cursor
            segments.append({"kind": "literal", "bytes": gap})
            raw_ranges.append((cursor, gap))
        elif offset < cursor:
            raise local_images.LocalImageError(
                "local_images_archive_invalid",
                "overlapping blob spans in bundle analysis",
            )
        if digest in remote_present:
            segments.append({"kind": "cached", "digest": digest, "bytes": size})
            cached_blobs += 1
            cached_bytes += size
        else:
            segments.append({"kind": "upload_blob", "digest": digest, "bytes": size})
            raw_ranges.append((offset, size))
            upload_blobs += 1
            upload_blob_bytes += size
        cursor = offset + size

    if cursor < archive_bytes:
        tail = archive_bytes - cursor
        segments.append({"kind": "literal", "bytes": tail})
        raw_ranges.append((cursor, tail))

    source_ranges: list[tuple[int, int]] = []
    for off, length in raw_ranges:
        if length <= 0:
            continue
        if source_ranges and source_ranges[-1][0] + source_ranges[-1][1] == off:
            prev_off, prev_len = source_ranges[-1]
            source_ranges[-1] = (prev_off, prev_len + length)
        else:
            source_ranges.append((off, length))

    sparse_bytes = sum(length for _, length in source_ranges)
    if (
        len(segments) > MAX_ASSEMBLY_SEGMENTS
        or sum(seg["bytes"] for seg in segments) != archive_bytes
        or sparse_bytes <= 0
    ):
        raise local_images.LocalImageError(
            "local_images_archive_invalid",
            "delta assembly plan failed structural invariants",
        )

    return {
        "segments": segments,
        "source_ranges": source_ranges,
        "sparse_bytes": sparse_bytes,
        "archive_bytes": archive_bytes,
        "cached_blobs": cached_blobs,
        "cached_bytes": cached_bytes,
        "upload_blobs": upload_blobs,
        "upload_blob_bytes": upload_blob_bytes,
        "all_blob_digests": all_blob_digests,
    }


def chunk_source_ranges(
    source_ranges: list[tuple[int, int]], start: int, length: int
) -> list[tuple[int, int]]:
    """Slice ``[start, start + length)`` of a sparse stream into archive byte spans."""
    if type(start) is not int or type(length) is not int or start < 0 or length <= 0:
        raise ValueError("invalid sparse chunk slice")
    slices: list[tuple[int, int]] = []
    logical_pos = 0
    remaining = length
    for file_off, span_len in source_ranges:
        span_end = logical_pos + span_len
        if span_end <= start:
            logical_pos = span_end
            continue
        take_offset_in_span = max(0, start - logical_pos)
        take = min(remaining, span_len - take_offset_in_span)
        if take > 0:
            slices.append((file_off + take_offset_in_span, take))
            remaining -= take
        logical_pos = span_end
        if remaining == 0:
            break
    if remaining != 0:
        raise ValueError("sparse chunk slice exceeds source ranges")
    return slices


def cleanup_blob_cache(blobs_root, *, now=None, pin_digests=None, max_bytes=None):
    """Enforce TTL, 2-receipt-per-target pinning, and byte cap on remote blob cache."""
    import errno
    import json
    import os
    import re
    import stat
    import time

    now_ts = time.time() if now is None else now
    cap_bytes = 4 * 1024**3 if max_bytes is None else max_bytes
    ttl_seconds = 14 * 86400
    keep_receipts = 2
    pinned = set(pin_digests or ())

    if not os.path.lexists(blobs_root):
        return {"retained_blobs": 0, "retained_bytes": 0, "evicted_blobs": 0}

    def _check_dir(path):
        try:
            fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENOTDIR, errno.EACCES, errno.EPERM):
                raise ValueError("unsafe_blob_cache", {"errno": exc.errno}) from None
            raise
        try:
            finfo = os.fstat(fd)
            if (
                finfo.st_uid != os.geteuid()
                or stat.S_IMODE(finfo.st_mode) != 0o700
                or not stat.S_ISDIR(finfo.st_mode)
            ):
                raise ValueError(
                    "unsafe_blob_cache",
                    {
                        "expected_mode": 448,
                        "actual_mode": stat.S_IMODE(finfo.st_mode),
                        "expected_uid": os.geteuid(),
                        "actual_uid": finfo.st_uid,
                    },
                )
        except BaseException:
            os.close(fd)
            raise
        return fd

    def _reg_info_ok(info):
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_nlink != 1
        ):
            raise ValueError(
                "unsafe_blob_cache",
                {
                    "expected_mode": 384,
                    "actual_mode": stat.S_IMODE(info.st_mode),
                    "expected_uid": os.geteuid(),
                    "actual_uid": info.st_uid,
                    "links": info.st_nlink,
                },
            )
        return info

    def _check_reg(path):
        return _reg_info_ok(os.lstat(path))

    def _open_reg(path):
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.EISDIR, errno.ENXIO, errno.EACCES, errno.EPERM):
                raise ValueError("unsafe_blob_cache", {"errno": exc.errno}) from None
            raise
        try:
            return fd, _reg_info_ok(os.fstat(fd))
        except BaseException:
            os.close(fd)
            raise

    def _closed(pairs):
        out = {}
        for key, value in pairs:
            if key in out:
                raise ValueError("duplicate_blob_key")
            out[key] = value
        return out

    root_fd = _check_dir(blobs_root)
    sha_fd = None
    targets_fd = None
    staging_fd = None
    evicted = 0
    try:
        top_entries = os.listdir(blobs_root)
        for item in top_entries:
            if item not in ("sha256", "targets", "staging"):
                raise ValueError("unsafe_blob_cache")

        sha_dir = blobs_root + "/sha256"
        targets_dir = blobs_root + "/targets"
        staging_dir = blobs_root + "/staging"
        if os.path.lexists(sha_dir):
            sha_fd = _check_dir(sha_dir)
        if os.path.lexists(targets_dir):
            targets_fd = _check_dir(targets_dir)
        if os.path.lexists(staging_dir):
            staging_fd = _check_dir(staging_dir)
            for sname in sorted(os.listdir(staging_dir)):
                sfull = staging_dir + "/" + sname
                if not re.fullmatch(r"(?:[0-9a-f]{64}|\.tmp-[0-9a-f]{64}-[0-9a-f]{32})", sname):
                    raise ValueError("unsafe_blob_cache")
                _check_reg(sfull)
                os.unlink(sfull)
            os.fsync(staging_fd)

        referenced = set(pinned)
        newest_referenced = set(pinned)

        if targets_fd is not None:
            target_entries = sorted(os.listdir(targets_dir))
            if len(target_entries) > 256:
                raise ValueError("unsafe_blob_cache")
            for name in target_entries:
                full = targets_dir + "/" + name
                if re.fullmatch(r"\.tmp-[0-9a-f]{64}-[0-9a-f]{32}", name):
                    _check_reg(full)
                    os.unlink(full)
                    continue
                if not re.fullmatch(r"[0-9a-f]{64}\.json", name):
                    raise ValueError("unsafe_blob_cache")
                tfd, tinfo = _open_reg(full)
                try:
                    if tinfo.st_size > 262144:
                        raise ValueError("unsafe_blob_cache")
                    raw = os.read(tfd, 262145)
                finally:
                    os.close(tfd)
                try:
                    doc = json.loads(raw, object_pairs_hook=_closed)
                except (ValueError, UnicodeError):
                    os.unlink(full)
                    continue
                if (
                    not isinstance(doc, dict)
                    or doc.get("schema") != 1
                    or not isinstance(doc.get("receipts"), list)
                ):
                    os.unlink(full)
                    continue
                kept_receipts = []
                dirty = False
                for entry in doc["receipts"]:
                    if (
                        not isinstance(entry, dict)
                        or not isinstance(entry.get("receipt_digest"), str)
                        or not re.fullmatch(r"sha256:[0-9a-f]{64}", entry["receipt_digest"])
                        or type(entry.get("updated_at")) is not int
                        or not isinstance(entry.get("blobs"), list)
                    ):
                        dirty = True
                        continue
                    if now_ts - entry["updated_at"] > ttl_seconds:
                        dirty = True
                        continue
                    valid_blobs = [
                        b for b in entry["blobs"]
                        if isinstance(b, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", b)
                    ]
                    if len(valid_blobs) != len(entry["blobs"]):
                        dirty = True
                    kept_receipts.append({
                        "receipt_digest": entry["receipt_digest"],
                        "updated_at": entry["updated_at"],
                        "blobs": valid_blobs,
                    })
                kept_receipts.sort(key=lambda item: item["updated_at"], reverse=True)
                if len(kept_receipts) > keep_receipts:
                    kept_receipts = kept_receipts[:keep_receipts]
                    dirty = True
                if not kept_receipts:
                    os.unlink(full)
                    continue
                if dirty:
                    new_doc = {
                        "schema": 1,
                        "project": doc.get("project", ""),
                        "environment": doc.get("environment", ""),
                        "receipts": kept_receipts,
                    }
                    tmp_path = targets_dir + "/.tmp-" + name[:-5] + "-" + os.urandom(16).hex()
                    wfd = os.open(tmp_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
                    try:
                        payload = json.dumps(new_doc, sort_keys=True, separators=(",", ":")).encode()
                        view = memoryview(payload)
                        while view:
                            n = os.write(wfd, view)
                            if n <= 0:
                                raise OSError("short_target_write")
                            view = view[n:]
                        os.fsync(wfd)
                    finally:
                        os.close(wfd)
                    _check_reg(full)
                    os.replace(tmp_path, full)
                for idx, entry in enumerate(kept_receipts):
                    referenced.update(entry["blobs"])
                    if idx == 0:
                        newest_referenced.update(entry["blobs"])
            os.fsync(targets_fd)

        kept_blobs = []
        total_bytes = 0
        if sha_fd is not None:
            blob_entries = sorted(os.listdir(sha_dir))
            for name in blob_entries:
                full = sha_dir + "/" + name
                if re.fullmatch(r"\.tmp-[0-9a-f]{64}-[0-9a-f]{32}", name):
                    _check_reg(full)
                    os.unlink(full)
                    continue
                if not re.fullmatch(r"[0-9a-f]{64}", name):
                    raise ValueError("unsafe_blob_cache")
                binfo = _check_reg(full)
                digest = "sha256:" + name
                if digest not in referenced or (
                    now_ts - binfo.st_mtime > ttl_seconds and digest not in pinned
                ):
                    os.unlink(full)
                    evicted += 1
                    continue
                kept_blobs.append((
                    digest in pinned,
                    digest in newest_referenced,
                    binfo.st_mtime,
                    name,
                    binfo.st_size,
                ))
                total_bytes += binfo.st_size

            kept_blobs.sort()
            remaining = []
            for item in kept_blobs:
                is_pinned, _is_newest, _mtime, name, bsize = item
                if total_bytes > cap_bytes and not is_pinned:
                    os.unlink(sha_dir + "/" + name)
                    total_bytes -= bsize
                    evicted += 1
                else:
                    remaining.append(item)
            os.fsync(sha_fd)
            retained_count = len(remaining)
        else:
            retained_count = 0

        os.fsync(root_fd)
        return {
            "retained_blobs": retained_count,
            "retained_bytes": total_bytes,
            "evicted_blobs": evicted,
        }
    finally:
        if staging_fd is not None:
            os.close(staging_fd)
        if sha_fd is not None:
            os.close(sha_fd)
        if targets_fd is not None:
            os.close(targets_fd)
        os.close(root_fd)


def probe_blob_cache():
    """Read-only remote probe reporting which verified blobs exist in cache."""
    import errno
    import hashlib
    import json
    import os
    import re
    import stat
    import sys

    status = {
        "phase": "blob_probe",
        "values": {},
        "effects": {"cache": "unchanged", "load": "not_started", "reservation": "retained"},
    }

    def _emit(payload):
        print(json.dumps(payload, separators=(",", ":")), flush=True)

    def _refuse(code):
        _emit({"schema": 1, "state": "refused", "code": code, **status})
        raise SystemExit(74)

    def _closed(pairs):
        out = {}
        for key, value in pairs:
            if key in out:
                raise ValueError("duplicate_blob_key")
            out[key] = value
        return out

    def _check_dir(path):
        try:
            fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENOTDIR, errno.EACCES, errno.EPERM):
                status["values"] = {"errno": exc.errno}
                raise ValueError("unsafe_blob_cache") from None
            raise
        try:
            info = os.fstat(fd)
            if (
                not stat.S_ISDIR(info.st_mode)
                or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o700
            ):
                status["values"] = {
                    "expected_mode": 448,
                    "actual_mode": stat.S_IMODE(info.st_mode),
                    "expected_uid": os.geteuid(),
                    "actual_uid": info.st_uid,
                }
                raise ValueError("unsafe_blob_cache")
        finally:
            os.close(fd)

    def _open_reg(path):
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.EISDIR, errno.ENXIO, errno.EACCES, errno.EPERM):
                status["values"] = {"errno": exc.errno}
                raise ValueError("unsafe_blob_cache") from None
            raise
        try:
            finfo = os.fstat(fd)
            if (
                not stat.S_ISREG(finfo.st_mode)
                or finfo.st_uid != os.geteuid()
                or stat.S_IMODE(finfo.st_mode) != 0o600
                or finfo.st_nlink != 1
            ):
                status["values"] = {
                    "expected_mode": 384,
                    "actual_mode": stat.S_IMODE(finfo.st_mode),
                    "expected_uid": os.geteuid(),
                    "actual_uid": finfo.st_uid,
                    "links": finfo.st_nlink,
                }
                raise ValueError("unsafe_blob_cache")
            return fd, finfo
        except BaseException:
            os.close(fd)
            raise

    try:
        root = sys.argv[1]
        if not root.startswith("/"):
            _refuse("chunk_protocol_invalid")
        raw = sys.stdin.buffer.readline(1048577)
        if len(raw) > 1048576 or not raw.endswith(b"\n"):
            _refuse("chunk_protocol_invalid")
        request = json.loads(raw, object_pairs_hook=_closed)
        if (
            not isinstance(request, dict)
            or set(request) != {"schema", "blobs"}
            or type(request["schema"]) is not int
            or request["schema"] != 1
            or not isinstance(request["blobs"], list)
            or len(request["blobs"]) > 4096
        ):
            _refuse("chunk_protocol_invalid")
        for item in request["blobs"]:
            if (
                not isinstance(item, dict)
                or set(item) != {"digest", "bytes"}
                or not isinstance(item["digest"], str)
                or not re.fullmatch(r"sha256:[0-9a-f]{64}", item["digest"])
                or type(item["bytes"]) is not int
                or item["bytes"] <= 0
            ):
                _refuse("chunk_protocol_invalid")

        blobs_root = root + "/blobs"
        sha_dir = blobs_root + "/sha256"
        if not os.path.lexists(blobs_root) or not os.path.lexists(sha_dir):
            if os.path.lexists(blobs_root):
                _check_dir(blobs_root)
            _emit({"schema": 1, "state": "blob-inventory", "present": [], "invalid": []})
            return

        _check_dir(blobs_root)
        _check_dir(sha_dir)
        present = []
        invalid = []
        seen = set()
        for item in request["blobs"]:
            digest = item["digest"]
            if digest in seen:
                continue
            seen.add(digest)
            hex_digest = digest[7:]
            blob_path = sha_dir + "/" + hex_digest
            try:
                fd, finfo = _open_reg(blob_path)
            except FileNotFoundError:
                continue
            try:
                if finfo.st_size != item["bytes"]:
                    invalid.append(digest)
                    continue
                hasher = hashlib.sha256()
                count = 0
                while True:
                    chunk = os.read(fd, 1048576)
                    if not chunk:
                        break
                    hasher.update(chunk)
                    count += len(chunk)
                if count == item["bytes"] and "sha256:" + hasher.hexdigest() == digest:
                    present.append(digest)
                else:
                    invalid.append(digest)
            finally:
                os.close(fd)

        _emit({"schema": 1, "state": "blob-inventory", "present": present, "invalid": invalid})
    except ValueError as err:
        code = err.args[0] if err.args and err.args[0] == "unsafe_blob_cache" else "chunk_protocol_invalid"
        if len(err.args) > 1 and isinstance(err.args[1], dict):
            status["values"] = err.args[1]
        _refuse(code)
    except Exception:
        _refuse("chunk_operation_failed")


def commit_blob_cache_target():
    """Record a published receipt's blob pin list and run bounded cache cleanup."""
    import errno
    import fcntl
    import hashlib
    import json
    import os
    import re
    import signal
    import stat
    import sys
    import time

    status = {
        "phase": "blob_cache",
        "values": {},
        "effects": {"cache": "unknown", "load": "completed", "reservation": "released"},
    }

    def _emit(payload):
        print(json.dumps(payload, separators=(",", ":")), flush=True)

    def _refuse(code):
        _emit({"schema": 1, "state": "refused", "code": code, **status})
        raise SystemExit(74)

    def _closed(pairs):
        out = {}
        for key, value in pairs:
            if key in out:
                raise ValueError("duplicate_blob_key")
            out[key] = value
        return out

    def _check_dir(path):
        try:
            fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENOTDIR, errno.EACCES, errno.EPERM):
                raise ValueError("unsafe_blob_cache") from None
            raise
        try:
            info = os.fstat(fd)
            if (
                not stat.S_ISDIR(info.st_mode)
                or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o700
            ):
                raise ValueError("unsafe_blob_cache")
        finally:
            os.close(fd)

    def _check_reg(fd_or_path, *, is_fd=False):
        info = os.fstat(fd_or_path) if is_fd else os.lstat(fd_or_path)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_nlink != 1
        ):
            raise ValueError("unsafe_blob_cache")
        return info

    def _open_reg(path):
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.EISDIR, errno.ENXIO, errno.EACCES, errno.EPERM):
                raise ValueError("unsafe_blob_cache") from None
            raise
        try:
            return fd, _check_reg(fd, is_fd=True)
        except BaseException:
            os.close(fd)
            raise

    fence = -1
    alarm_armed = False
    try:
        root, raw_timeout = sys.argv[1:3]
        if not root.startswith("/"):
            _refuse("chunk_protocol_invalid")
        timeout = int(raw_timeout)
        if not 1 <= timeout <= 86400:
            _refuse("chunk_protocol_invalid")
        def _expired(_number, _frame):
            raise TimeoutError("blob_cache_timeout")
        signal.signal(signal.SIGALRM, _expired)
        signal.alarm(timeout)
        alarm_armed = True
        raw = sys.stdin.buffer.readline(262145)
        if len(raw) > 262144 or not raw.endswith(b"\n"):
            _refuse("chunk_protocol_invalid")
        req = json.loads(raw, object_pairs_hook=_closed)
        if (
            not isinstance(req, dict)
            or set(req) != {"schema", "project", "environment", "receipt_digest", "blobs"}
            or type(req["schema"]) is not int
            or req["schema"] != 1
            or not isinstance(req["project"], str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", req["project"])
            or not isinstance(req["environment"], str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", req["environment"])
            or not isinstance(req["receipt_digest"], str)
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", req["receipt_digest"])
            or not isinstance(req["blobs"], list)
            or len(req["blobs"]) > 4096
            or any(not isinstance(b, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", b) for b in req["blobs"])
        ):
            _refuse("chunk_protocol_invalid")

        if os.path.lexists(root + "/load-unverified"):
            _refuse("target_busy")
        fence = os.open(root + "/load-fence.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        _check_reg(fence, is_fd=True)
        try:
            fcntl.flock(fence, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            _refuse("target_busy")
        if os.path.lexists(root + "/load-unverified"):
            _refuse("target_busy")

        blobs_root = root + "/blobs"
        sha_dir = blobs_root + "/sha256"
        targets_dir = blobs_root + "/targets"
        staging_dir = blobs_root + "/staging"
        for d in (blobs_root, sha_dir, targets_dir):
            os.makedirs(d, mode=0o700, exist_ok=True)
            _check_dir(d)
        if os.path.lexists(staging_dir):
            _check_dir(staging_dir)

        dedup_blobs = sorted(set(req["blobs"]))
        for digest in dedup_blobs:
            hex_digest = digest[7:]
            staged_path = staging_dir + "/" + hex_digest
            dest_path = sha_dir + "/" + hex_digest
            if os.path.lexists(staged_path):
                sfd, _ = _open_reg(staged_path)
                shash = hashlib.sha256()
                try:
                    while True:
                        chunk = os.read(sfd, 1048576)
                        if not chunk:
                            break
                        shash.update(chunk)
                finally:
                    os.close(sfd)
                if "sha256:" + shash.hexdigest() == digest:
                    if os.path.lexists(dest_path):
                        _check_reg(dest_path)
                    os.replace(staged_path, dest_path)
                    dfd, _ = _open_reg(dest_path)
                    try:
                        os.utime(dfd, None)
                    finally:
                        os.close(dfd)
                else:
                    os.unlink(staged_path)
            elif os.path.lexists(dest_path):
                dfd, _ = _open_reg(dest_path)
                try:
                    os.utime(dfd, None)
                finally:
                    os.close(dfd)
        sdir_fd = os.open(sha_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(sdir_fd)
        finally:
            os.close(sdir_fd)

        tkey = hashlib.sha256((req["project"] + "\0" + req["environment"]).encode("utf-8")).hexdigest()
        target_file = targets_dir + "/" + tkey + ".json"
        existing = []
        if os.path.lexists(target_file):
            tfd, tinfo = _open_reg(target_file)
            try:
                if tinfo.st_size > 262144:
                    raise ValueError("unsafe_blob_cache")
                try:
                    old = json.loads(os.read(tfd, 262145), object_pairs_hook=_closed)
                    if isinstance(old, dict) and isinstance(old.get("receipts"), list):
                        existing = [
                            item for item in old["receipts"]
                            if isinstance(item, dict) and item.get("receipt_digest") != req["receipt_digest"]
                        ]
                except (ValueError, UnicodeError):
                    existing = []
            finally:
                os.close(tfd)

        now_int = int(time.time())
        new_entry = {
            "receipt_digest": req["receipt_digest"],
            "updated_at": now_int,
            "blobs": dedup_blobs,
        }
        receipts = [new_entry] + existing
        receipts = receipts[:2]

        payload = json.dumps(
            {
                "schema": 1,
                "project": req["project"],
                "environment": req["environment"],
                "receipts": receipts,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        tmp_path = targets_dir + "/.tmp-" + tkey + "-" + os.urandom(16).hex()
        wfd = os.open(tmp_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        try:
            view = memoryview(payload)
            while view:
                n = os.write(wfd, view)
                if n <= 0:
                    raise OSError("short_target_write")
                view = view[n:]
            os.fsync(wfd)
        finally:
            os.close(wfd)
        os.replace(tmp_path, target_file)

        summary = cleanup_blob_cache(blobs_root, pin_digests=dedup_blobs)
        _emit({"schema": 1, "state": "blob-cache-committed", **summary})
    except ValueError as err:
        code = err.args[0] if err.args and err.args[0] == "unsafe_blob_cache" else "chunk_protocol_invalid"
        if len(err.args) > 1 and isinstance(err.args[1], dict):
            status["values"] = err.args[1]
        _refuse(code)
    except Exception:
        _refuse("chunk_operation_failed")
    finally:
        if alarm_armed:
            signal.alarm(0)
        if fence >= 0:
            os.close(fence)


BLOB_CACHE_CLEANUP_PROGRAM = inspect.getsource(cleanup_blob_cache)
PROBE_BLOBS_PROGRAM = inspect.getsource(probe_blob_cache) + "\nprobe_blob_cache()\n"
COMMIT_BLOBS_PROGRAM = (
    BLOB_CACHE_CLEANUP_PROGRAM
    + "\n"
    + inspect.getsource(commit_blob_cache_target)
    + "\ncommit_blob_cache_target()\n"
)
