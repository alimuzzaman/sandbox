"""Contained, bounded collection of job artifacts."""

from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import os
import shlex
import stat
import tarfile
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from sandbox.services.redaction import redact_stored_name, redact_text
from .models import Lifecycle, TERMINAL_LIFECYCLES
from .storage import StoragePressureError

MAX_ARTIFACTS = 50
MAX_ARTIFACT_BYTES = 256 * 1024 * 1024
MAX_ARTIFACT_TOTAL_BYTES = 512 * 1024 * 1024
MAX_ARCHIVE_ENTRIES = 10_000
PRIVATE_CAPTURE_KIND = 'server-exec-capture-v1'
PRIVATE_CAPTURE_MAX_BYTES = 1 << 20
PRIVATE_CAPTURE_RETENTION_SECONDS = 7 * 24 * 3600
# A declared path that was not kept has a row too, with the cause in ``reason``.
MISSING = "missing"
NOT_COLLECTED = "not_collected"
MAX_REASON_CHARS = 300


class ArtifactError(RuntimeError):
    pass


class ArtifactMissing(ArtifactError):
    pass


class ArtifactCollectionBusy(ArtifactError):
    """Another process is still copying this job's artifacts."""


class ArtifactNotFound(RuntimeError):
    """The job exists but has no artifact with this id."""

    error_code = "artifact_not_found"
    retryable = False

    def __init__(self, job_id: str, artifact_id: str) -> None:
        super().__init__(f"artifact_not_found: job {job_id} has no artifact {artifact_id!r}; "
                         f"`sb job-artifacts {job_id}` lists them")


class ArtifactUnavailable(RuntimeError):
    """The job declared this file, but its bytes are not kept."""

    error_code = "artifact_unavailable"
    retryable = False


def read_private_capture(storage, job_id, metadata, *, offset, max_bytes):
    """Validate the complete small immutable artifact before returning bytes.

    It is not a host-file reader: all opened names are fixed ledger-relative
    artifact IDs, with no links and owner-only directories/files.
    """
    import re
    from .models import validate_job_id
    identifier = metadata.get('artifact_id')
    if (metadata.get('kind') != PRIVATE_CAPTURE_KIND or metadata.get('job_id') != job_id or not isinstance(identifier, str)
            or re.fullmatch(r'[0-9a-f]{24}', identifier) is None
            or metadata.get('stored_relative_path') != str(Path('artifacts') / identifier)
            or type(metadata.get('size_bytes')) is not int or not 0 <= metadata['size_bytes'] <= PRIVATE_CAPTURE_MAX_BYTES
            or not isinstance(metadata.get('sha256'), str) or re.fullmatch(r'[0-9a-f]{64}', metadata['sha256']) is None
            or metadata.get('status', 'available') != 'available'
            or type(offset) is not int or offset < 0 or type(max_bytes) is not int or not 1 <= max_bytes <= PRIVATE_CAPTURE_MAX_BYTES):
        raise ArtifactError('private capture metadata is invalid or unavailable')
    try:
        expiry = datetime.fromisoformat(metadata['expires_at'].replace('Z', '+00:00'))
        created = datetime.fromisoformat(metadata['created_at'].replace('Z', '+00:00'))
        if (expiry.utcoffset() is None or created.utcoffset() is None
                or expiry <= datetime.now(timezone.utc) or expiry <= created
                or (expiry - created).total_seconds() > PRIVATE_CAPTURE_RETENTION_SECONDS):
            raise ValueError()
    except (KeyError, AttributeError, TypeError, ValueError):
        raise ArtifactError('private capture retention expired or is unavailable') from None
    descriptors = []
    try:
        root = os.open(storage.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        descriptors.append(root)
        for name in (validate_job_id(job_id), 'artifacts'):
            info = os.fstat(descriptors[-1])
            if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
                    or stat.S_IMODE(info.st_mode) != 0o700):
                raise ArtifactError('private capture directory identity changed')
            descriptors.append(os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptors[-1]))
        info = os.fstat(descriptors[-1])
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700):
            raise ArtifactError('private capture directory is not owner-only')
        fd = os.open(identifier, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=descriptors[-1])
        descriptors.append(fd)
        before = os.fstat(fd)
        if (not stat.S_ISREG(before.st_mode) or before.st_uid != os.geteuid() or before.st_nlink != 1
                or stat.S_IMODE(before.st_mode) != 0o600 or before.st_size != metadata['size_bytes']):
            raise ArtifactError('private capture file identity changed')
        chunks, remaining = [], before.st_size
        while remaining:
            chunk = os.read(fd, min(65536, remaining))
            if not chunk:
                raise ArtifactError('private capture ended before its bound size')
            chunks.append(chunk)
            remaining -= len(chunk)
        data = b''.join(chunks)
        after = os.fstat(fd)
        if (os.read(fd, 1) or not _same_file_observation(before, after)
                or after.st_uid != before.st_uid or after.st_mode != before.st_mode or after.st_nlink != 1
                or hashlib.sha256(data).hexdigest() != metadata['sha256']):
            raise ArtifactError('private capture bytes changed')
        return data[offset:offset + max_bytes]
    except OSError:
        raise ArtifactError('private capture file is missing or unavailable') from None
    finally:
        for fd in reversed(descriptors):
            os.close(fd)


def _digest(path: Path) -> str:
    value = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            value.update(chunk)
    return value.hexdigest()


def _copy_exact(input_stream, output_stream, expected_size: int) -> int:
    remaining = expected_size
    copied = 0
    while remaining:
        chunk = input_stream.read(min(1024 * 1024, remaining))
        if not chunk:
            raise ArtifactError("artifact shrank during collection")
        output_stream.write(chunk)
        copied += len(chunk)
        remaining -= len(chunk)
    if input_stream.read(1):
        raise ArtifactError("artifact grew during collection")
    return copied


def _same_file_observation(before: os.stat_result, after: os.stat_result) -> bool:
    return all(getattr(before, field) == getattr(after, field) for field in (
        "st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns"))


def _literal_paths(declared_paths: tuple[str, ...]) -> tuple[str, ...]:
    """Each declared path once, in order; one declaration can hold several lines."""
    values = []
    for raw in declared_paths:
        if not isinstance(raw, str):
            raise ArtifactError("artifact path must be a literal relative string")
        values.extend(value for line in raw.splitlines() if (value := line.strip()))
    return tuple(dict.fromkeys(values))


def _contained_source(root: Path, declared: str) -> Path:
    relative = Path(declared)
    if relative.is_absolute() or not relative.parts or ".." in relative.parts:
        raise ArtifactError(f"artifact path escapes project: {declared}")
    current = root
    try:
        for part in relative.parts:
            current = current / part
            info = current.lstat()
            if stat.S_ISLNK(info.st_mode):
                raise ArtifactError(f"artifact symlink is not allowed: {declared}")
    except (FileNotFoundError, NotADirectoryError) as exc:
        raise ArtifactMissing(f"artifact does not exist: {declared}") from exc
    source = current.resolve(strict=True)
    if source != root and root not in source.parents:
        raise ArtifactError(f"artifact path escapes project: {declared}")
    return source


def _open_regular(path: Path):
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode):
        os.close(fd)
        raise ArtifactError(f"artifact is not a regular file: {path.name}")
    return fd, info


def _archive_entries(source: Path, *, excluded: Path | None = None) -> list[tuple[Path, str, os.stat_result]]:
    top = source.name or "artifact"
    entries: list[tuple[Path, str, os.stat_result]] = []

    def visit(path: Path, archive_name: str) -> None:
        if excluded is not None and (path == excluded or excluded in path.parents):
            return
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode):
            raise ArtifactError(f"artifact symlink is not allowed: {path.relative_to(source)}")
        if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
            raise ArtifactError(
                f"artifact directory entries must be a regular file or directory: {path.relative_to(source)}")
        entries.append((path, archive_name, info))
        if len(entries) > MAX_ARCHIVE_ENTRIES:
            raise ArtifactError("artifact archive entry count limit exceeded")
        if stat.S_ISDIR(info.st_mode):
            for child in sorted(path.iterdir(), key=lambda item: item.name):
                visit(child, f"{archive_name}/{child.name}")

    visit(source, top)
    return entries


def _write_archive(storage, source: Path, stored: Path, *, excluded: Path | None = None,
                   max_source_bytes: int = MAX_ARTIFACT_BYTES) -> None:
    entries = _archive_entries(source, excluded=excluded)
    planned_bytes = sum(info.st_size for _path, _name, info in entries if stat.S_ISREG(info.st_mode))
    if planned_bytes > max_source_bytes:
        raise ArtifactError(f"artifact exceeds size limit: {source.name}")
    storage.require_capacity(planned_bytes + len(entries) * 1_024 + 1_024)
    live_bytes = 0
    try:
        with tarfile.open(stored, "w", format=tarfile.GNU_FORMAT) as archive:
            for path, name, observed in entries:
                info = tarfile.TarInfo(name)
                info.mtime = 0
                info.uid = info.gid = 0
                info.uname = info.gname = ""
                if stat.S_ISDIR(observed.st_mode):
                    info.type = tarfile.DIRTYPE
                    info.mode = 0o755
                    info.size = 0
                    archive.addfile(info)
                    continue
                fd, current = _open_regular(path)
                try:
                    if (current.st_dev != observed.st_dev or current.st_ino != observed.st_ino or
                            current.st_size != observed.st_size):
                        raise ArtifactError(f"artifact changed during collection: {path.name}")
                    live_bytes += current.st_size
                    if live_bytes > max_source_bytes:
                        raise ArtifactError(f"artifact exceeds size limit: {source.name}")
                    info.mode = 0o644
                    info.size = current.st_size
                    with os.fdopen(fd, "rb", closefd=False) as handle:
                        try:
                            archive.addfile(info, handle)
                        except (OSError, EOFError) as exc:
                            raise ArtifactError(f"artifact changed during collection: {path.name}") from exc
                        after = os.fstat(fd)
                    if not _same_file_observation(current, after):
                        raise ArtifactError(f"artifact changed during collection: {path.name}")
                finally:
                    os.close(fd)
    except BaseException:
        stored.unlink(missing_ok=True)
        raise
    os.chmod(stored, 0o600)


def _artifact_id(job_id: str, declared: str) -> str:
    return hashlib.sha256(f"{job_id}:{declared}".encode()).hexdigest()[:24]


def _shown_names(declared: str | None, display_name: str, kind: str = "file") -> tuple[str | None, str]:
    """The row's ``declared_path`` and ``display_name`` without credentials.

    A credential can span a slash, so a redacted path also gives the name.
    """
    shown = redact_stored_name(declared) if declared else declared
    if shown == declared:
        return declared, redact_stored_name(display_name)
    return shown, (Path(shown).name or shown) + (".tar" if kind == "archive" else "")


def _collect_one(storage, repository, job_id: str, *, root: Path, destination: Path,
                 declared: str, total_size: int) -> dict:
    source = _contained_source(root, declared)
    info = source.lstat()
    artifact_id = _artifact_id(job_id, declared)
    stored = destination / artifact_id
    kind = "file"
    display_name = source.name
    if stat.S_ISREG(info.st_mode):
        fd, current = _open_regular(source)
        try:
            if not _same_file_observation(info, current):
                raise ArtifactError(f"artifact changed during collection: {declared}")
            size = current.st_size
            if size > MAX_ARTIFACT_BYTES:
                raise ArtifactError(f"artifact exceeds size limit: {declared}")
            if total_size + size > MAX_ARTIFACT_TOTAL_BYTES:
                raise ArtifactError("artifact total size limit exceeded")
            storage.require_capacity(size)
            with os.fdopen(fd, "rb", closefd=False) as input_stream, stored.open("xb") as output_stream:
                copied = _copy_exact(input_stream, output_stream, size)
                after = os.fstat(fd)
                if copied != size or not _same_file_observation(current, after):
                    raise ArtifactError(f"artifact changed during collection: {declared}")
                output_stream.flush()
                os.fsync(output_stream.fileno())
            os.chmod(stored, 0o600)
        except BaseException:
            stored.unlink(missing_ok=True)
            raise
        finally:
            os.close(fd)
    elif stat.S_ISDIR(info.st_mode):
        kind = "archive"
        display_name = f"{source.name or 'artifact'}.tar"
        _write_archive(storage, source, stored, excluded=destination.resolve(),
                       max_source_bytes=min(MAX_ARTIFACT_BYTES,
                                            MAX_ARTIFACT_TOTAL_BYTES - total_size))
        size = stored.stat().st_size
        if size > MAX_ARTIFACT_BYTES:
            stored.unlink(missing_ok=True)
            raise ArtifactError(f"artifact exceeds size limit: {declared}")
    else:
        raise ArtifactError(f"artifact must be a regular file or directory: {declared}")
    try:
        if total_size + size > MAX_ARTIFACT_TOTAL_BYTES:
            raise ArtifactError("artifact total size limit exceeded")
        digest = _digest(stored)
        media_type = "application/x-tar" if kind == "archive" else "application/octet-stream"
        shown, display_name = _shown_names(declared, display_name, kind)
        repository.add_artifact(
            job_id, artifact_id=artifact_id, display_name=display_name,
            stored_relative_path=str(Path("artifacts") / artifact_id), declared_path=shown,
            size_bytes=size, sha256=digest, kind=kind, media_type=media_type, replace=True,
        )
    except BaseException:
        stored.unlink(missing_ok=True)
        raise
    return {
        "artifact_id": artifact_id, "display_name": display_name, "kind": kind,
        "size_bytes": size, "sha256": digest, "media_type": media_type,
    }


def _reason(exc: Exception) -> str:
    if isinstance(exc, (ArtifactError, StoragePressureError)):
        text = str(exc)
    elif isinstance(exc, OSError):
        # Its message can hold an absolute path; the error name is enough.
        text = f"artifact could not be copied: {errno.errorcode.get(exc.errno, type(exc).__name__)}"
    else:
        text = f"artifact could not be copied: {type(exc).__name__}"
    return redact_text(text)[:MAX_REASON_CHARS]


@contextmanager
def _claim(directory: Path, *, wait: bool) -> Iterator[None]:
    """Hold the job's collection claim: a lock on its own directory.

    Held means a collector is copying. The kernel drops the lock when that
    process dies, so a crashed collector never holds the job.
    """
    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:
            raise ArtifactCollectionBusy("artifacts of this job are still being collected") from None
        yield
    finally:
        os.close(descriptor)


def collect(storage, repository, job_id: str, *, project_root: str | Path,
            declared_paths: tuple[str, ...], by_supervisor: bool = True) -> list[dict]:
    """Keep every declared path that can be kept.

    Each path that cannot is recorded with its reason; the first such error is
    raised after all paths were tried. The claim is held for the whole copy.

    The supervisor waits for another collector to finish, then keeps the files
    that one recorded and collects only the paths that it did not: it may have
    died halfway, or looked before the command wrote the file. A reconciler
    does not wait (``ArtifactCollectionBusy``) and never repeats a collection
    that began, which the job's artifact directory records.
    """
    root = Path(project_root).resolve()
    directory = storage.job_dir(job_id)
    with _claim(directory, wait=by_supervisor):
        destination = directory / "artifacts"
        resumed = False
        try:
            destination.mkdir(mode=0o700)
        except FileExistsError:
            if not by_supervisor:
                raise ArtifactError("artifacts of this job were already collected") from None
            resumed = True
        # Checked after mkdir: another collector may have finished, the job
        # ended and cleanup removed the directory since the caller looked.
        if repository.get(job_id)["lifecycle"] in TERMINAL_LIFECYCLES:
            if not resumed:
                destination.rmdir()
            raise ArtifactError("the job already ended; its workspace is no longer its own")
        kept = {row["artifact_id"]: row for row in repository.snapshot(job_id)["artifacts"]
                if row["status"] == "available"} if resumed else {}
        return _collect_all(storage, repository, job_id, root=root, destination=destination,
                            declared_paths=declared_paths, kept=kept)


def _collect_all(storage, repository, job_id: str, *, root: Path, destination: Path,
                 declared_paths: tuple[str, ...], kept: dict[str, dict]) -> list[dict]:
    results: list[dict] = []
    first_error = None
    # A row can outlive its bytes: an interrupt right after the row was
    # committed removes the file. Only a row whose bytes are there is kept.
    kept = {artifact_id: row for artifact_id, row in kept.items()
            if _bytes_present(destination / artifact_id, row["size_bytes"])}
    total_size = sum(row["size_bytes"] for row in kept.values())
    for index, declared in enumerate(_literal_paths(declared_paths)):
        artifact_id = _artifact_id(job_id, declared)
        if artifact_id in kept:
            results.append({name: kept[artifact_id][name] for name in (
                "artifact_id", "display_name", "kind", "size_bytes", "sha256", "media_type")})
            continue
        try:
            if index >= MAX_ARTIFACTS:
                raise ArtifactError("artifact count limit exceeded")
            # Bytes without a row: a collector died while it copied them.
            (destination / artifact_id).unlink(missing_ok=True)
            results.append(_collect_one(
                storage, repository, job_id, root=root, destination=destination, declared=declared,
                total_size=total_size))
            total_size += results[-1]["size_bytes"]
        except Exception as exc:  # noqa: BLE001 - one bad path must not lose the others
            first_error = first_error or exc
            shown, display_name = _shown_names(declared, Path(declared).name or declared)
            repository.add_artifact(
                job_id, artifact_id=artifact_id,
                display_name=display_name, stored_relative_path="",
                declared_path=shown, size_bytes=0, sha256="",
                status=MISSING if isinstance(exc, ArtifactMissing) else NOT_COLLECTED,
                reason=_reason(exc), replace=True)
    if first_error is not None:
        raise first_error
    return results


def _bytes_present(stored: Path, size: int) -> bool:
    try:
        info = stored.lstat()
    except OSError:
        return False
    return stat.S_ISREG(info.st_mode) and info.st_size == size


def keep_after_failure(storage, repository, descriptor: dict, *, by_supervisor: bool = True) -> bool:
    """Collect a job that did not succeed; never changes or hides its outcome.

    False only for a reconciler: another collector is still copying, so the
    caller must not end the job or give up its workspace.
    """
    try:
        if descriptor.get("artifact_paths") and descriptor.get("execution_runtime") != "managed_native":
            collect(storage, repository, descriptor["job_id"], project_root=descriptor["cwd"],
                    declared_paths=tuple(descriptor["artifact_paths"]), by_supervisor=by_supervisor)
    except ArtifactCollectionBusy:
        return False
    except Exception:  # noqa: BLE001 - recorded per path; the job's own failure stands
        pass
    return True


def keep_after_loss(storage, repository, job_id: str) -> bool:
    """Collect for a reconciler, from the job's retained descriptor.

    False: another collector is still copying. Reconcilers use ``ending``,
    which also holds the claim while the job ends.
    """
    try:
        if repository.get(job_id)["lifecycle"] not in (Lifecycle.RUNNING.value, Lifecycle.CANCELLING.value):
            return True
        descriptor = json.loads((storage.job_dir(job_id) / "descriptor.json").read_text())
    except Exception:  # noqa: BLE001 - without it nothing can be located
        return True
    if isinstance(descriptor, dict) and descriptor.get("job_id") == job_id:
        return keep_after_failure(storage, repository, descriptor, by_supervisor=False)
    return True


@contextmanager
def ending(storage, repository, job_id: str) -> Iterator[bool]:
    """Collect for a job a reconciler is about to end; True when it may end it.

    End the job inside the block: the claim is held there, so no supervisor
    copies from a workspace that is being given up. On False another collector
    has the claim, perhaps the job's own supervisor with its real result:
    leave the job as it is, and a later reconcile looks again.
    """
    with ExitStack() as held:
        free = keep_after_loss(storage, repository, job_id)
        if free:
            try:
                held.enter_context(_claim(storage.job_dir(job_id), wait=False))
            except ArtifactCollectionBusy:
                free = False
            except (FileNotFoundError, NotADirectoryError):
                pass  # no job directory to lock, so nothing can be copied into it
            except OSError:
                # The claim could not be checked (no descriptors left, say).
                # Another collector may hold it, so the job is left alone.
                free = False
        yield free


def _declared_after_end(state: dict) -> tuple[str, ...]:
    """The paths an ended job declared; empty while it runs or when unknown."""
    submission = state.get("submission")
    if state.get("lifecycle") not in TERMINAL_LIFECYCLES or not isinstance(submission, dict):
        return ()
    try:
        return _literal_paths(tuple(submission.get("artifact_paths") or ()))
    except (ArtifactError, TypeError):
        return ()


def listed(snapshot: dict, recorded: list[dict]) -> list[dict]:
    """The job's artifact rows, plus one for each declared path without a row.

    An ended job lacks a row when it never ran, its files could not be
    located, or an older runtime ended it. No row shows a credential that a
    declared path holds; a row an older runtime recorded can still have one.
    """
    rows = []
    for row in recorded:
        shown, display_name = _shown_names(row.get("declared_path"), row["display_name"], row.get("kind"))
        rows.append({**row, "declared_path": shown, "display_name": display_name})
    known = {row["artifact_id"] for row in rows}
    for declared in _declared_after_end(snapshot):
        artifact_id = _artifact_id(snapshot["job_id"], declared)
        if artifact_id not in known:
            shown, display_name = _shown_names(declared, Path(declared).name or declared)
            rows.append({
                "artifact_id": artifact_id, "job_id": snapshot["job_id"], "declared_path": shown,
                "stored_relative_path": "", "display_name": display_name,
                "kind": "file", "size_bytes": 0, "sha256": "",
                "media_type": "application/octet-stream", "created_at": snapshot.get("finished_at"),
                "expires_at": None, "status": NOT_COLLECTED,
                "reason": "the job ended before this path was collected",
            })
    return rows


def kept_count(rows) -> int:
    """Artifacts that were collected, whether or not cleanup removed them since."""
    return sum(row.get("status") not in (MISSING, NOT_COLLECTED) for row in rows)


def why_unavailable(row: dict) -> str | None:
    """Why the row's bytes cannot be read, or ``None`` when they can."""
    status = row.get("status", "available")
    if status == "available":
        return None
    return f"{row.get('declared_path') or row.get('display_name')} {status}: {row.get('reason')}"


def require_available(row: dict) -> None:
    if problem := why_unavailable(row):
        raise ArtifactUnavailable(f"artifact_unavailable: {problem}")


def _without_row(job: dict, rows) -> int:
    """How many entries ``listed`` adds to ``rows``, for a state of this ledger."""
    ids = {row.get("artifact_id") for row in rows}
    return sum(_artifact_id(job["job_id"], declared) not in ids for declared in _declared_after_end(job))


def fetch_hint(state: dict, remote: str | None = None) -> str:
    """How to fetch what an unsuccessful job, or its children, declared; or empty.

    A remote's hint counts recorded rows only: an older runtime there lists
    nothing for a declared path without one, so the command would show nothing.
    """
    if state.get("lifecycle") not in TERMINAL_LIFECYCLES or state["lifecycle"] == Lifecycle.SUCCEEDED.value:
        return ""
    where = ["--remote", remote] if remote else []
    commands = []
    for job in (state, *(state.get("children") or ())):
        rows = job.get("artifacts") or ()
        available = sum(row.get("status") == "available" for row in rows)
        absent = len(rows) - available + (0 if remote else _without_row(job, rows))
        if available + absent and job.get("lifecycle") != Lifecycle.SUCCEEDED.value:
            commands.append(f"`{shlex.join(['sb', 'job-artifacts', job['job_id'], *where])}` "
                            f"({available} kept, {absent} not available)")
    if not commands:
        return ""
    more = f" and {len(commands) - 3} more failed jobs" if len(commands) > 3 else ""
    return (f"Declared files: {', '.join(commands[:3])}{more}. Fetch one with "
            f"`{shlex.join(['sb', 'job-artifact-get', 'JOB', 'ARTIFACT', *where, '--output-file', 'FILE'])}`.")
