"""Validate private artifact pages and publish verified file bytes."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import tempfile
from collections.abc import Callable
from pathlib import Path

from sandbox.jobs.artifacts import MAX_ARTIFACT_BYTES

# Base64 expansion plus envelope overhead stays below the 1 MiB control reply cap.
REMOTE_ARTIFACT_PAGE_BYTES = 512 * 1024
_MAX_ARTIFACT_REPLY_BYTES = 4 * ((REMOTE_ARTIFACT_PAGE_BYTES + 2) // 3) + 4096


class ArtifactTransferError(RuntimeError):
    """A file transfer failed without including artifact contents in the error."""


def decode_artifact_page(stdout: str, *, job_id: str, artifact_id: str, offset: int,
                         max_bytes: int, size_bytes: int, sha256: str) -> bytes:
    """Decode one controller reply for the explicit file destination."""
    if not isinstance(stdout, str) or len(stdout) > _MAX_ARTIFACT_REPLY_BYTES or not stdout.isascii():
        raise ArtifactTransferError("artifact chunk response is missing or exceeds its envelope bounds")
    try:
        page = json.loads(stdout)
    except (ValueError, RecursionError):
        raise ArtifactTransferError("artifact chunk response is not valid JSON") from None
    if (not isinstance(page, dict) or page.get("ok") is not True
            or page.get("job_id") != job_id or page.get("artifact_id") != artifact_id
            or page.get("status") != "available" or page.get("encoding") != "base64"
            or type(page.get("offset")) is not int or page["offset"] != offset
            or type(page.get("size_bytes")) is not int or page["size_bytes"] != size_bytes
            or page.get("sha256") != sha256):
        raise ArtifactTransferError("artifact chunk response does not match the requested artifact")

    expected_bytes = min(max_bytes, size_bytes - offset)
    next_offset = offset + expected_bytes
    data = page.get("data")
    if (type(page.get("bytes_read")) is not int or page["bytes_read"] != expected_bytes
            or type(page.get("next_offset")) is not int or page["next_offset"] != next_offset
            or page.get("has_more") is not (next_offset < size_bytes)
            or not isinstance(data, str) or len(data) != 4 * ((expected_bytes + 2) // 3)):
        raise ArtifactTransferError("artifact chunk size or pagination is invalid")
    try:
        chunk = base64.b64decode(data, validate=True)
    except ValueError:
        raise ArtifactTransferError("artifact chunk base64 is invalid") from None
    if len(chunk) != expected_bytes:
        raise ArtifactTransferError("artifact chunk size does not match its decoded bytes")
    return chunk


def download_artifact_file(destination: str | Path, metadata: dict,
                           fetch: Callable[[int], bytes]) -> None:
    """Write pages to an owner-only temporary file and publish after verification."""
    if metadata.get("status", "available") != "available":
        raise ArtifactTransferError("artifact metadata is unavailable")
    size_bytes = metadata.get("size_bytes")
    sha256 = metadata.get("sha256")
    if type(size_bytes) is not int or not 0 <= size_bytes <= MAX_ARTIFACT_BYTES:
        raise ArtifactTransferError("artifact size metadata is invalid")
    if not isinstance(sha256, str) or re.fullmatch(r"[0-9a-f]{64}", sha256) is None:
        raise ArtifactTransferError("artifact sha256 metadata is invalid")

    target = Path(destination).expanduser().resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{target.name}.", dir=target.parent)
    digest = hashlib.sha256()
    offset = 0
    try:
        with os.fdopen(fd, "wb") as handle:
            while True:
                chunk = fetch(offset)
                if len(chunk) > size_bytes - offset:
                    raise ArtifactTransferError("artifact download exceeds declared size")
                if not chunk and offset < size_bytes:
                    raise ArtifactTransferError("artifact download ended before declared size")
                handle.write(chunk)
                digest.update(chunk)
                offset += len(chunk)
                if offset == size_bytes:
                    break
            if digest.hexdigest() != sha256:
                raise ArtifactTransferError("artifact sha256 validation failed")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
    finally:
        Path(temporary).unlink(missing_ok=True)
