"""Durable, bounded job-output storage and presentation.

The supervisor is the only pipe reader.  This module persists bytes locally before
any CLI/MCP consumer sees them, so disconnecting a caller cannot back-pressure a
test process.
"""

from __future__ import annotations

import base64
import fcntl
import hashlib
import json
import os
import re
import time
from bisect import bisect_right
from contextlib import contextmanager
from datetime import datetime, timezone
from dataclasses import dataclass
from itertools import chain
from pathlib import Path
from typing import Any, Iterable, Iterator

from sandbox.services.redaction import RedactionError, StreamingRedactor

from .models import OutputProfile, OutputQuery, validate_job_id
from .storage import StoragePressureError


class OutputError(RuntimeError):
    pass


class OutputCursorError(OutputError):
    pass


_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _utc() -> float:
    return time.time()


_CURSOR_MAX = (1 << 63) - 1
_OUTPUT_STREAMS = frozenset({"combined", "stdout", "stderr"})


def _rendered_bytes(data: str) -> int:
    """Return the UTF-8 size of the exact response data string.

    ``bytes_read`` intentionally keeps its legacy page-accounting meaning. This
    separate count is measured
    after decoding, control-code filtering, base64 encoding, and any profile
    rendering so callers can account for the bytes they actually received.
    """
    return len(data.encode("utf-8"))


def _cursor(job_id: str, stream: str, sequence: int, offset: int = 0) -> str:
    """Encode the v2 opaque output position.

    ``sequence`` identifies the event and ``offset`` is a byte position inside
    that event.  The offset is deliberately part of the cursor rather than a
    separate query selector so a capped page can be resumed without dropping a
    suffix of a large event.
    """
    if (not isinstance(job_id, str) or not job_id or
            stream not in _OUTPUT_STREAMS or
            isinstance(sequence, bool) or not isinstance(sequence, int) or
            not 0 <= sequence <= _CURSOR_MAX or
            isinstance(offset, bool) or not isinstance(offset, int) or
            not 0 <= offset <= _CURSOR_MAX):
        raise OutputCursorError("output cursor position is invalid")
    payload = json.dumps({"v": 2, "j": job_id, "s": stream, "q": sequence, "o": offset},
                         separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(payload).decode().rstrip("=")


def _decode_cursor(value: str) -> dict[str, Any]:
    """Decode one strict, URL-safe JSON cursor envelope.

    A legacy v1 envelope omitted ``v`` and ``o``.  It remains readable for
    reconnecting callers, but every newly emitted cursor is v2.
    """
    if not isinstance(value, str) or not value or not re.fullmatch(r"[A-Za-z0-9_-]+={0,2}", value):
        raise ValueError
    unpadded = value.rstrip("=")
    if len(unpadded) % 4 == 1:
        raise ValueError
    encoded = unpadded + "=" * (-len(unpadded) % 4)
    payload = base64.b64decode(encoded, altchars=b"-_", validate=True)

    duplicates: list[str] = []

    def pairs(items):
        result = {}
        for key, item in items:
            if key in result:
                duplicates.append(str(key))
            result[key] = item
        return result

    decoded = json.loads(payload.decode("utf-8"), object_pairs_hook=pairs)
    if duplicates or not isinstance(decoded, dict):
        raise ValueError
    return decoded


def _parse_cursor(value: str, job_id: str, stream: str) -> tuple[int, int]:
    """Return ``(sequence, offset)`` for a v1 or v2 cursor.

    Parsing is intentionally strict: no unknown envelope keys, booleans, float
    positions, unbounded integers, or cross-job/stream cursors are accepted.
    """
    try:
        decoded = _decode_cursor(value)
        keys = set(decoded)
        if keys == {"j", "s", "q"}:
            sequence, offset = decoded["q"], 0
        elif (keys == {"v", "j", "s", "q", "o"} and
              isinstance(decoded["v"], int) and not isinstance(decoded["v"], bool) and
              decoded["v"] == 2):
            sequence, offset = decoded["q"], decoded["o"]
        else:
            raise ValueError
        if decoded["j"] != job_id or decoded["s"] != stream or stream not in _OUTPUT_STREAMS:
            raise ValueError
        for position in (sequence, offset):
            if (isinstance(position, bool) or not isinstance(position, int) or
                    not 0 <= position <= _CURSOR_MAX):
                raise ValueError
        return sequence, offset
    except (UnicodeDecodeError, ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        raise OutputCursorError("output cursor is invalid for this job and stream") from exc


def _parse_since(value: str) -> float:
    """Accept an RFC 3339 timestamp or a finite Unix-seconds value."""
    try:
        timestamp = float(value)
    except ValueError:
        try:
            timestamp = datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc).timestamp()
        except ValueError as exc:
            raise OutputError("output since value is invalid") from exc
    if timestamp != timestamp or timestamp in {float("inf"), float("-inf")}:
        raise OutputError("output since value is invalid")
    return timestamp


@dataclass(frozen=True)
class OutputEvent:
    sequence: int
    stream: str
    offset: int
    size: int
    timestamp: float

    def as_dict(self) -> dict[str, Any]:
        return {"sequence": self.sequence, "stream": self.stream, "offset": self.offset,
                "size": self.size, "timestamp": self.timestamp}


def _parse_event(line: bytes) -> OutputEvent:
    return OutputEvent(**json.loads(line))


class _EventIndex:
    """Read-only view of a job's event index, fixed at its size when opened.

    The index is append-only and its sequences only rise, so a position is found
    by bisecting byte offsets and a tail is read from the end. No operation
    parses more events than its caller consumes, apart from the bisection.
    """

    block_bytes = 8_192

    def __init__(self, path: Path) -> None:
        try:
            self._handle = path.open("rb")
        except FileNotFoundError:
            self._handle, self.end = None, 0
        else:
            self.end = os.fstat(self._handle.fileno()).st_size

    def __enter__(self) -> _EventIndex:
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def close(self) -> None:
        if self._handle is not None:
            self._handle.close()

    def _line(self, position: int) -> tuple[int, bytes]:
        """The first non-blank line from a line start, and the offset after it."""
        while position < self.end:
            self._handle.seek(position)
            line = self._handle.readline(self.end - position)
            if not line:
                break
            position += len(line)
            if line.strip():
                return position, line
        return self.end, b""

    def forward(self, position: int = 0) -> Iterator[OutputEvent]:
        while True:
            position, line = self._line(position)
            if not line:
                return
            yield _parse_event(line)

    def backward(self) -> Iterator[OutputEvent]:
        position, partial = self.end, b""
        while position:
            size = min(self.block_bytes, position)
            position -= size
            self._handle.seek(position)
            partial, *lines = (self._handle.read(size) + partial).split(b"\n")
            for line in reversed(lines):
                if line.strip():
                    yield _parse_event(line)
        if partial.strip():
            yield _parse_event(partial)

    def locate(self, sequence: int) -> int:
        """Offset of the first event at or after ``sequence``; the end if none."""
        low, high = 0, self.end
        while low < high:
            middle = (low + high) // 2
            start = middle
            if middle > low:
                # Align to the next line start; ``low`` already is one.
                self._handle.seek(middle - 1)
                start = middle - 1 + len(self._handle.readline(self.end - middle + 1))
            if start >= high:
                high = middle
                continue
            after, line = self._line(start)
            if not line or _parse_event(line).sequence >= sequence:
                high = middle
            else:
                low = after
        return low


def _signature(info: os.stat_result) -> tuple[int, int, int]:
    return info.st_ino, info.st_size, info.st_mtime_ns


class _WriterState:
    """What the writer knows of the retained files, so appends never reread them."""

    def __init__(self, segments: dict[str, list[Path]]) -> None:
        self.segments = segments
        self.stream_bytes = dict.fromkeys(segments, 0)
        self.last_segment_bytes = dict.fromkeys(segments, 0)
        self.stream_digests = {stream: hashlib.sha256() for stream in segments}
        self.stream_events = dict.fromkeys(segments, 0)
        self.index_digest = hashlib.sha256()
        self.next_sequence = 0
        self.event_bytes = 0
        # Each file as this writer last left it; one it has not seen is absent.
        self.signatures: dict[Path, tuple[int, int, int]] = {}

    def add_index_line(self, line: bytes, event: OutputEvent | None) -> None:
        self.index_digest.update(line)
        if event is not None:
            self.stream_events[event.stream] += 1
            self.event_bytes += event.size


class JobOutputStore:
    """Append-only segmented byte streams plus a combined order index for one job."""

    segment_bytes = 1_048_576

    def __init__(self, storage, repository, job_id: str, *, secrets: Iterable[bytes | str] = ()) -> None:
        self.storage = storage
        self.repository = repository
        self.job_id = validate_job_id(job_id)
        self.directory = storage.job_dir(job_id) / "output"
        self.directory.mkdir(mode=0o700, exist_ok=True)
        self._redactors = {"stdout": StreamingRedactor(secrets), "stderr": StreamingRedactor(secrets)}
        self._state: _WriterState | None = None

    def _legacy_path(self, stream: str) -> Path:
        if stream not in {"stdout", "stderr"}:
            raise OutputError("output stream is invalid")
        return self.directory / f"{stream}.bin"

    def _segments_dir(self, stream: str) -> Path:
        if stream not in {"stdout", "stderr"}:
            raise OutputError("output stream is invalid")
        return self.directory / stream

    def _segment_paths(self, stream: str) -> list[Path]:
        directory = self._segments_dir(stream)
        if directory.exists():
            return sorted(directory.glob("*.bin"))
        legacy = self._legacy_path(stream)
        return [legacy] if legacy.exists() else []

    @contextmanager
    def _writer_lock(self) -> Iterator[None]:
        """Exclude every other writer of this job, in this process or another.

        The lock is on the output directory itself, so it adds no file to it and
        the kernel drops it when a writer dies.
        """
        try:
            descriptor = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX)
                yield
            finally:
                os.close(descriptor)
        except OSError as exc:
            raise OutputError("durable output storage failed") from exc

    def _load_state(self) -> _WriterState:
        """Read the retained files once: on the first write, and to seal them."""
        state = _WriterState({stream: self._segment_paths(stream) for stream in self._redactors})
        for stream, segments in state.segments.items():
            for path in segments:
                size = 0
                with path.open("rb") as handle:
                    for chunk in iter(lambda: handle.read(65_536), b""):
                        state.stream_digests[stream].update(chunk)
                        size += len(chunk)
                    state.signatures[path] = _signature(os.fstat(handle.fileno()))
                state.stream_bytes[stream] += size
                state.last_segment_bytes[stream] = size
        if self._events_path.exists():
            last = b""
            with self._events_path.open("rb") as handle:
                for line in handle:
                    state.add_index_line(line, _parse_event(line) if line.strip() else None)
                    last = line
                state.signatures[self._events_path] = _signature(os.fstat(handle.fileno()))
            state.next_sequence = self._next_sequence(last)
        return state

    @staticmethod
    def _next_sequence(last: bytes) -> int:
        return int(json.loads(last)["sequence"]) + 1 if last else 0

    def _next_segment(self, stream: str, segments: list[Path]) -> Path:
        number = int(segments[-1].stem) + 1 if segments else 0
        return self._segments_dir(stream) / f"{number:08d}.bin"

    def _is_legacy(self, stream: str, segments: list[Path]) -> bool:
        return bool(segments) and segments[-1] == self._legacy_path(stream)

    def _writer_state(self, stream: str) -> _WriterState:
        """The writer state, reloaded when the files are not as this store left them.

        Call it under the writer lock. Another writer's commit changes the index;
        one that died before its commit changed the last segment or began the
        next one. Earlier segments are full and never written again, so they are
        read only by a reload: a fresh store, or sealing.
        """
        state = self._state
        if state is not None:
            segments = state.segments[stream]
            unseen = (self._segments_dir(stream) if self._is_legacy(stream, segments)
                      else self._next_segment(stream, segments))
            for path in (self._events_path, *segments[-1:], unseen):
                try:
                    current = _signature(path.stat())
                except FileNotFoundError:
                    current = None
                if current != state.signatures.get(path):
                    state = None
                    break
        if state is None:
            state = self._state = self._load_state()
        return state

    @staticmethod
    def _append_file(state: _WriterState, path: Path, content) -> None:
        with path.open("ab", buffering=0) as handle:
            os.chmod(path, 0o600); written = handle.write(content); os.fsync(handle.fileno())
            state.signatures[path] = _signature(os.fstat(handle.fileno()))
        if written != len(content):
            raise OSError("durable output write was incomplete")

    def _append_stream(self, state: _WriterState, stream: str, content: bytes) -> int:
        """Append bytes to numbered segments and return the logical stream offset."""
        offset = state.stream_bytes[stream]
        segments = state.segments[stream]
        # Old persisted jobs predate segmentation. Keep their one-file layout
        # readable and appendable instead of relocating logs during a read/write.
        legacy = self._is_legacy(stream, segments)
        if not legacy:
            self._segments_dir(stream).mkdir(mode=0o700, exist_ok=True)
        remaining = memoryview(content)
        while remaining:
            if not segments or (not legacy and state.last_segment_bytes[stream] >= self.segment_bytes):
                segments.append(self._next_segment(stream, segments))
                state.last_segment_bytes[stream] = 0
            amount = len(remaining) if legacy else min(
                len(remaining), self.segment_bytes - state.last_segment_bytes[stream])
            self._append_file(state, segments[-1], remaining[:amount])
            state.stream_digests[stream].update(remaining[:amount])
            state.last_segment_bytes[stream] += amount
            state.stream_bytes[stream] += amount
            remaining = remaining[amount:]
        return offset

    def _segment_ends(self, stream: str) -> tuple[list[Path], list[int]]:
        """The stream's segments and the logical offset after each."""
        paths, ends, end = self._segment_paths(stream), [], 0
        for path in paths:
            end += path.stat().st_size
            ends.append(end)
        return paths, ends

    def _read_stream(self, stream: str, offset: int, size: int,
                     segments: tuple[list[Path], list[int]] | None = None) -> bytes:
        paths, ends = segments or self._segment_ends(stream)
        chunks = []
        for number in range(bisect_right(ends, offset), len(paths)):
            with paths[number].open("rb") as handle:
                handle.seek(offset - (ends[number - 1] if number else 0))
                chunk = handle.read(size)
            chunks.append(chunk)
            size -= len(chunk)
            if size <= 0:
                break
            offset = ends[number]
        return b"".join(chunks)

    @property
    def _events_path(self) -> Path:
        return self.directory / "combined.jsonl"

    def append(self, stream: str, chunk: bytes, *, timestamp: float | None = None) -> OutputEvent | None:
        if stream not in self._redactors:
            raise OutputError("output stream is invalid")
        # Capacity is checked before the shared streaming redactor mutates its
        # carry state. A deferred partial token must not make a storage-pressure
        # failure appear successful until finalization.
        try:
            self.storage.require_capacity(len(chunk) + 512)
        except StoragePressureError as exc:
            raise OutputError("durable output storage pressure") from exc
        with self._writer_lock():
            content = self._redactors[stream].feed(chunk)
            return self._append_ready(stream, content, timestamp=timestamp)

    def finish(self, stream: str, *, timestamp: float | None = None) -> OutputEvent | None:
        if stream not in self._redactors:
            raise OutputError("output stream is invalid")
        with self._writer_lock():
            event = self._append_ready(stream, self._redactors[stream].finish(), timestamp=timestamp)
            self._index(self._writer_state(stream), stream, complete=True)
            return event

    def complete(self) -> str:
        """Seal all retained stream indexes and return combined integrity hash.

        The sealed counts and hashes come from the files as they are on disk now,
        not from what the writer remembers.
        """
        with self._writer_lock():
            state = self._state = self._load_state()
            for stream in ("stdout", "stderr", "combined"):
                self._index(state, stream, complete=True)
            return state.index_digest.hexdigest()

    def _append_ready(self, stream: str, content: bytes, *, timestamp: float | None) -> OutputEvent | None:
        """Store redacted bytes, then the index entry that publishes them, under the writer lock."""
        if not content:
            return None
        try:
            try:
                self.storage.require_capacity(len(content) + 512)
            except StoragePressureError as exc:
                raise OutputError("durable output storage pressure") from exc
            state = self._writer_state(stream)
            # A write that fails part way leaves the files unknown: forget them
            # first, so the next append reads what was really retained.
            self._state = None
            offset = self._append_stream(state, stream, content)
            event = OutputEvent(state.next_sequence, stream, offset, len(content), timestamp or _utc())
            line = (json.dumps(event.as_dict(), separators=(",", ":")) + "\n").encode()
            self._append_file(state, self._events_path, line)
            state.add_index_line(line, event)
            state.next_sequence += 1
            self._state = state
            self.repository.append_event(self.job_id, "output", event.as_dict())
            self._index(state, stream)
            self._index(state, "combined")
            return event
        except OSError as exc:
            raise OutputError("durable output storage failed") from exc

    @staticmethod
    def _has_unread(events: Iterable[OutputEvent], sequence: int, offset: int) -> bool:
        """Whether a cursor position has any retained bytes after it."""
        for event in events:
            if event.sequence < sequence:
                continue
            if event.sequence == sequence:
                return offset < event.size
            return True
        return False

    @staticmethod
    def _cursor_position(index: _EventIndex, stream: str, sequence: int, offset: int) -> int:
        """Locate a cursor, rejecting it outside the currently retained range."""
        first = next(index.forward(), None)
        if first is None:
            if (sequence, offset) != (0, 0):
                raise OutputCursorError("output cursor is outside the retained range")
            return 0
        next_sequence = next(index.backward()).sequence + 1
        if sequence < first.sequence or sequence > next_sequence:
            raise OutputCursorError("output cursor is outside the retained range")
        if sequence == next_sequence:
            if offset:
                raise OutputCursorError("output cursor is outside the retained range")
            return index.end
        position = index.locate(sequence)
        if not offset:
            return position
        event = next(index.forward(position), None)
        # A stream-specific cursor may legitimately point between two events in
        # the combined ordering.  An offset is meaningful only for the exact
        # event that belongs to the selected stream.
        if (event is None or event.sequence != sequence or
                (stream != "combined" and event.stream != stream) or offset >= event.size):
            raise OutputCursorError("output cursor is outside the retained range")
        return position

    def _index(self, state: _WriterState, stream: str, *, complete: bool = False) -> None:
        if stream == "combined":
            count = sum(state.stream_events.values())
            self.repository.upsert_output_stream(self.job_id, stream, bytes_stored=state.event_bytes,
                events_stored=count, next_sequence=count, complete=complete,
                sha256=state.index_digest.hexdigest() if self._events_path in state.signatures else None)
            return
        segments, count = state.segments[stream], state.stream_events[stream]
        self.repository.upsert_output_stream(self.job_id, stream, bytes_stored=state.stream_bytes[stream],
            events_stored=count, next_sequence=count, complete=complete,
            sha256=state.stream_digests[stream].hexdigest() if segments else None,
            segments=len(segments), last_segment_bytes=state.last_segment_bytes[stream])

    @staticmethod
    def _selected(events: Iterable[OutputEvent], stream: str) -> Iterator[OutputEvent]:
        return (event for event in events if stream == "combined" or event.stream == stream)

    def _wait_unread(self, end: int, stream: str, sequence: int, offset: int,
                     seconds: float) -> int | None:
        """Wait for unread bytes past ``end``; return where to look for them."""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            time.sleep(max(0, min(.1, deadline - time.monotonic())))
            with _EventIndex(self._events_path) as index:
                if index.end == end:
                    continue
                # Everything before ``end`` was already seen to hold nothing unread.
                position = end if index.end > end else index.locate(sequence)
                if self._has_unread(self._selected(index.forward(position), stream), sequence, offset):
                    return position
                end = index.end
        return None

    def _open_query(self, query: OutputQuery) -> tuple[_EventIndex, int, int, int]:
        """The open index, where to read from in it, and the cursor's sequence and offset."""
        stream = query.stream
        index = _EventIndex(self._events_path)
        try:
            if not query.cursor:
                first = next(index.forward(), None)
                return index, 0, first.sequence if first else 0, 0
            sequence, offset = _parse_cursor(query.cursor, self.job_id, stream)
            position = self._cursor_position(index, stream, sequence, offset)
            # A partial cursor already has a retained suffix.  Return it without
            # waiting; only a cursor at the retained end needs long-polling.
            if query.wait_seconds and not self._has_unread(
                    self._selected(index.forward(position), stream), sequence, offset):
                arrived = self._wait_unread(index.end, stream, sequence, offset, query.wait_seconds)
                if arrived is not None:
                    index.close()
                    index, position = _EventIndex(self._events_path), arrived
            return index, position, sequence, offset
        except BaseException:
            index.close()
            raise

    def read(self, query: OutputQuery) -> dict[str, Any]:
        """Return one bounded page, parsing the index no further than the page needs."""
        stream = query.stream
        index, position, start_sequence, start_offset = self._open_query(query)
        with index:
            source = index.backward() if query.tail_bytes is not None else index.forward(position)
            events = self._selected(source, stream)
            if query.since is not None:
                threshold = _parse_since(query.since)
                events = (event for event in events if event.timestamp >= threshold)
            if query.tail_bytes is not None:
                consumed = 0
                selected = []
                for event in events:
                    selected.append(event); consumed += event.size
                    if consumed >= query.tail_bytes:
                        break
                events = reversed(selected)
            line_filter = query.lines
            remaining_offset = query.offset or 0
            metadata, chunks, total = [], [], 0
            consumed_events = 0
            next_sequence, next_offset = start_sequence, start_offset
            current: tuple[OutputEvent, ...] = ()
            # One listing serves the whole page: the index was opened first, so
            # every event in it already has its bytes in these segments.
            segments: dict[str, tuple[list[Path], list[int]]] = {}
            for event in events:
                current = (event,)
                event_offset = start_offset if event.sequence == start_sequence else 0
                if remaining_offset:
                    available = max(0, event.size - event_offset)
                    if available <= remaining_offset:
                        remaining_offset -= available
                        next_sequence, next_offset = event.sequence + 1, 0
                        continue
                    event_offset += remaining_offset
                    remaining_offset = 0
                available = max(0, event.size - event_offset)
                if not available:
                    next_sequence, next_offset = event.sequence + 1, 0
                    continue
                read_limit = min(available, query.max_bytes - total)
                if read_limit <= 0:
                    break
                # Read only the bounded suffix needed by this page.  In particular,
                # profile caps applied by the service cannot cause an entire large
                # retained event to be loaded before it is truncated.
                if event.stream not in segments:
                    segments[event.stream] = self._segment_ends(event.stream)
                raw = self._read_event(event, stream, event_offset, read_limit,
                                       segments=segments[event.stream])
                if not raw:
                    next_sequence, next_offset = event.sequence + 1, 0
                    continue
                consumed_events += 1
                chunks.append(raw); total += len(raw)
                if not (query.cursor and event.sequence == start_sequence and start_offset):
                    metadata.append(event)
                if len(raw) < available:
                    next_sequence, next_offset = event.sequence, event_offset + len(raw)
                    break
                next_sequence, next_offset = event.sequence + 1, 0
                if consumed_events >= query.max_events or total >= query.max_bytes:
                    break
            # The rest of the selection is read only up to its first unread event.
            has_more = self._has_unread(chain(current, events), next_sequence, next_offset)
            first, last = next(index.forward(), None), next(index.backward(), None)
        data = b"".join(chunks)
        if line_filter is not None and query.encoding == "utf8":
            data = b"".join(data.splitlines(keepends=True)[-line_filter:])
        if query.encoding == "base64":
            rendered = base64.b64encode(data).decode()
        else:
            rendered = _CONTROL.sub("", data.decode("utf-8", errors="replace"))
        return {"ok": True, "job_id": self.job_id, "stream": stream, "profile": query.profile,
                "encoding": query.encoding, "data": rendered,
                "events": [event.as_dict() for event in metadata], "bytes_read": len(data),
                "rendered_bytes": _rendered_bytes(rendered),
                "events_read": len(metadata), "cursor": _cursor(self.job_id, stream, next_sequence, next_offset),
                "has_more": has_more, "bounded": True,
                "retained": {"first_sequence": first.sequence if first else 0,
                             "next_sequence": last.sequence + 1 if last else 0}}

    def _read_event(self, event: OutputEvent, stream: str, offset: int = 0,
                    size: int | None = None, *,
                    segments: tuple[list[Path], list[int]] | None = None) -> bytes:
        available = max(0, event.size - offset)
        if size is None:
            size = available
        return self._read_stream(event.stream, event.offset + offset, min(size, available), segments)


def present_output(page: dict[str, Any], profile: OutputProfile) -> dict[str, Any]:
    """Apply a display-only profile to a bounded retained-output page."""
    if profile.mode == "full" or page["encoding"] == "base64":
        result = dict(page)
        result["rendered_bytes"] = _rendered_bytes(result["data"])
        return result
    source_lines = page["data"].splitlines(keepends=True)
    lines = source_lines
    events = list(page.get("events") or ())
    events_align_to_lines = bool(events) and len(events) == len(source_lines)
    # Output profiles are deliberately declarative. Treat include/exclude values
    # as case-insensitive literals rather than executable filters or unbounded
    # regular expressions.
    def matches(line: str, patterns: tuple[str, ...]) -> bool:
        folded = line.casefold()
        return any(pattern.casefold() in folded for pattern in patterns)

    selected = list(range(len(lines)))
    if profile.mode == "quiet":
        selected = []
    else:
        include = profile.include
        if profile.mode == "errors":
            include = (*include, "error", "fail", "exception")
        if include:
            matching = {index for index, line in enumerate(lines) if matches(line, include)}
            if profile.before or profile.after:
                contextual = set()
                for index in matching:
                    contextual.update(range(max(0, index - profile.before),
                                            min(len(lines), index + profile.after + 1)))
                matching = contextual
            selected = sorted(matching)
        if profile.exclude:
            selected = [index for index in selected if not matches(lines[index], profile.exclude)]
        if profile.mode == "sampled":
            if profile.every_lines:
                selected = [index for index in selected if (index + 1) % profile.every_lines == 0]
            if profile.every_events and events_align_to_lines:
                selected = [index for index in selected if (index + 1) % profile.every_events == 0]
            if profile.every_seconds and events_align_to_lines:
                last_timestamp = None
                sampled = []
                for index in selected:
                    timestamp = events[index].get("timestamp")
                    if not isinstance(timestamp, (int, float)):
                        continue
                    if last_timestamp is None or timestamp - last_timestamp >= profile.every_seconds:
                        sampled.append(index); last_timestamp = timestamp
                selected = sampled
    lines = [lines[index] for index in selected]
    if profile.mode == "smart":
        seen: set[str] = set(); compact = []
        for line in lines:
            if not profile.deduplicate or line not in seen:
                compact.append(line); seen.add(line)
        lines = compact
    if profile.timestamps and events_align_to_lines:
        lines = [f"[{events[index].get('timestamp')}] {line}"
                 for index, line in zip(selected, lines)]
    if profile.stream_prefixes and events_align_to_lines:
        lines = [f"[{events[index].get('stream', 'combined')}] {line}"
                 for index, line in zip(selected, lines)]
    result = dict(page)
    rendered = "".join(lines)
    bounded = rendered.encode("utf-8")[:profile.max_bytes].decode("utf-8", errors="ignore")
    result["data"] = bounded
    result["rendered_bytes"] = _rendered_bytes(bounded)
    if events_align_to_lines:
        result["events"] = [events[index] for index in selected[:profile.max_events]]
        result["events_read"] = len(result["events"])
    result["presentation"] = profile.mode
    if profile.heartbeat_seconds:
        result["presentation_heartbeat"] = {
            "interval_seconds": profile.heartbeat_seconds,
            "retained_events_observed": len(events),
        }
    return result
