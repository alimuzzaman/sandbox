"""Data operations for a RexEnv instance: snapshot, restore, db, logs, mail, licensing.

See docs/research/rexenv-runtime.md sections 1 and 5. WordPress and PHP work
runs inside the instance's namespace through ``RexClient.run``; files under
``wp_dir`` and the snapshot directory are read and written here as the
Sandbox user, through the shared ``sandbox-rex`` group. Nothing here calls
Docker.

Every mutating call first checks the binding's ``site_id`` against
``rex site list``, so a stale or foreign binding never resets a database.
Errors carry a stable ``code`` and never a constant's or secret's value.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import ipaddress
import json
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
import shutil
import stat
import tarfile
import uuid
from typing import Any, Callable, Iterable, Mapping, Sequence
import urllib.error
import urllib.parse
import urllib.request

from sandbox.runtimes.rexenv.client import (RexClient, RexError, RunResult, instance_gid,
                                            php_paths)

MANIFEST = "manifest.json"
DB_FILE = "db.sql"
UPLOADS_FILE = "uploads.tar.gz"
MANIFEST_FORMAT = 1
MANIFEST_MAX_BYTES = 1 << 20
DEFAULT_LOG_ROOT = Path("/var/lib/sandbox-rexenv/.local/share/rexenv/logs")
DEFAULT_MAILPIT_URL = "http://127.0.0.1:28025"

# Sandbox only acts on its own sites, named sb-<instance>.rex (section 5).
NATIVE_NAME_RE = re.compile(r"sb-[a-z0-9](?:[a-z0-9.-]{0,120}[a-z0-9])?\.rex")
SNAPSHOT_NAME_RE = re.compile(r"[A-Za-z0-9@][A-Za-z0-9._@-]{0,63}")
CONSTANT_RE = re.compile(r"[A-Z_][A-Z0-9_]{0,63}")
MUPLUGIN_FILE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}\.json")
MESSAGE_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
PHP_MINOR_RE = re.compile(r"(\d+\.\d+)(?:\.\d+)?")

# Instance-wide log files under RexEnv's log dir (core/logs.rs targets_for_site).
# Every Sandbox site shares them; wp-debug is the site's own file.
LOG_SOURCES = {
    "nginx": "nginx-error.log",
    "nginx-access": "nginx-access.log",
    "php": "php-fpm-{minor}.log",
    "mariadb": "mariadb-error.log",
    "mysql": "mysql-error.log",
    "rexenv": "rexenv.log",
    "wp-debug": None,
}

READ_STATEMENTS = {"SELECT", "SHOW", "DESCRIBE", "DESC", "EXPLAIN", "WITH"}
WRITE_STATEMENTS = {"INSERT", "UPDATE", "DELETE", "REPLACE", "ALTER", "CREATE", "DROP",
                    "TRUNCATE", "GRANT", "REVOKE", "SET", "RENAME", "LOAD", "CALL",
                    "LOCK", "UNLOCK", "HANDLER", "DO", "FLUSH", "OPTIMIZE", "REPAIR",
                    "ANALYZE", "INSTALL", "UNINSTALL", "KILL", "RESET", "PURGE"}
_WRITE_WORDS = re.compile(
    r"\b(?:INSERT|UPDATE|DELETE|REPLACE|ALTER|CREATE|DROP|TRUNCATE|GRANT|REVOKE|RENAME|"
    r"LOAD|CALL|LOCK|OUTFILE|DUMPFILE|SLEEP|BENCHMARK|GET_LOCK)\b", re.IGNORECASE)


class DataError(RuntimeError):
    """A data operation refused or failed; ``code`` is stable for callers."""

    def __init__(self, code: str, message: str, *, details: Mapping[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.details = dict(details or {})

    def to_payload(self) -> dict:
        return {"ok": False, "error": self.code, "message": str(self), **self.details}


# ---------------------------------------------------------------- binding


def site_id(binding: Mapping[str, Any]) -> str:
    """The bound site id; a missing or empty one refuses (fail closed)."""
    value = binding.get("site_id") if isinstance(binding, Mapping) else None
    if isinstance(value, bool) or value is None or not str(value).strip():
        raise DataError("rexenv_binding_incomplete",
                        "the RexEnv binding has no site_id; reconcile the instance first")
    return str(value).strip()


def native_name(binding: Mapping[str, Any]) -> str:
    value = binding.get("native_name") if isinstance(binding, Mapping) else None
    if not isinstance(value, str) or not NATIVE_NAME_RE.fullmatch(value):
        raise DataError("rexenv_binding_invalid",
                        "the RexEnv binding has no Sandbox native name (sb-<instance>.rex)")
    return value


def verify_site(client: RexClient, binding: Mapping[str, Any], wp_dir: Path | None = None) -> dict:
    """Check the binding against ``rex site list`` and return the listed site.

    Refuses when the native name is missing, its id differs from the
    binding's ``site_id``, or its docroot is not ``wp_dir``.
    """
    expected = site_id(binding)
    name = native_name(binding)
    data = client.rex("site", "list")
    sites = data.get("sites") if isinstance(data, Mapping) else None
    if not isinstance(sites, list):
        raise DataError("rexenv_bad_reply", "rex site list gave no site list")
    matches = [s for s in sites if isinstance(s, Mapping) and s.get("domain") == name]
    if not matches:
        raise DataError("rexenv_site_missing", f"RexEnv has no site named {name}")
    if len(matches) > 1:
        raise DataError("rexenv_site_ambiguous", f"RexEnv lists {name} more than once")
    site = dict(matches[0])
    if str(site.get("id") or "") != expected:
        raise DataError("rexenv_site_mismatch",
                        f"{name} has another site id than the binding; refusing to touch it")
    path = site.get("path")
    if wp_dir is not None and isinstance(path, str) and path:
        if os.path.realpath(path) != os.path.realpath(str(wp_dir)):
            raise DataError("rexenv_site_mismatch",
                            f"{name} serves another docroot than this instance")
    return site


def wp_command(wp_dir: Path, *args: str) -> list[str]:
    return ["wp", f"--path={wp_dir}", *args]


def site_php(binding: Mapping[str, Any]) -> tuple[str, ...]:
    """Run-unit PATH entries for the site's own RexEnv PHP (WP-CLI needs mysqli)."""
    return php_paths(str(binding.get("php_version") or ""))


def _run_key(binding: Mapping[str, Any], operation: str, key: str | None) -> str:
    if key:
        return key
    return f"{operation}-{binding.get('native_name', 'site')}-{uuid.uuid4().hex[:8]}"


def _share_with_instance(path: Path, mode: int = 0o2770) -> None:
    """Give a Sandbox-owned folder the instance group, setgid and ``mode``.

    WP-CLI runs as the instance user, not the Sandbox user. 2770 lets it
    write (snapshot staging), 2750 only read and traverse (the snapshot root,
    a finished snapshot, a migration export). The change goes through a
    descriptor opened without following symlinks, and only on a folder the
    Sandbox user owns, so site code that can write the parent cannot point
    it at another file.
    """
    gid = instance_gid()
    if gid is not None and gid != os.getegid() and gid not in os.getgroups():
        raise DataError("rexenv_group_not_active",
                        f"this process is not in the RexEnv instance group (gid {gid}) yet; "
                        "log in again or restart the Sandbox MCP server")
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.geteuid():
            raise DataError("snapshot_dir_unsafe", f"{path} is not owned by the Sandbox user")
        if gid is not None and info.st_gid != gid:
            os.fchown(fd, -1, gid)
        os.fchmod(fd, mode)
    finally:
        os.close(fd)


def _wp(client: RexClient, wp_dir: Path, key: str, args: Sequence[str], *,
        timeout: int, code: str, action: str, redact: Iterable[str] = (),
        paths: Sequence[str] = ()) -> RunResult:
    result = client.run(key, wp_command(wp_dir, *args), cwd=str(wp_dir), timeout=timeout,
                        paths=tuple(paths))
    if result.returncode != 0:
        raise DataError(code, f"{action} failed (exit {result.returncode}): "
                              f"{_tail(result.stderr or result.stdout, redact)}")
    return result


def _tail(text: str, redact: Iterable[str] = ()) -> str:
    lines = (text or "").strip().splitlines()
    line = lines[-1][:400] if lines else "no output"
    for secret in redact:
        if secret:
            line = line.replace(secret, "[redacted]")
    return line


def _absolute(path: Path | str, what: str) -> Path:
    value = Path(path)
    if not value.is_absolute():
        raise DataError("path_not_absolute", f"{what} must be an absolute path")
    return value


# ---------------------------------------------------------------- files


def sha256_file(path: Path) -> str:
    """SHA-256 of a regular file; a FIFO is refused, a symlink fails with OSError."""
    digest = hashlib.sha256()
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise DataError("file_unsafe", f"{path} is not a regular file")
    with os.fdopen(fd, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _write_json(path: Path, data: Mapping[str, Any], mode: int = 0o640) -> None:
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w") as handle:
            json.dump(data, handle, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def _real_dir(path: Path, code: str, what: str) -> bool:
    """True when path is a real directory, False when absent; refuses a symlink."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise DataError(code, f"{what} is not a plain directory")
    return True


def _tar_filter(info: tarfile.TarInfo) -> tarfile.TarInfo:
    info.uid = info.gid = 0
    info.uname = info.gname = ""
    info.mode &= 0o777
    return info


def archive_uploads(uploads: Path, dest: Path) -> dict:
    """Write uploads into a gzip tar at dest, as the calling user.

    Symlinks are kept only when they stay inside uploads; special files and
    escaping links are skipped and listed. Returns file counts and checksum.
    """
    present = _real_dir(uploads, "uploads_unsafe", "wp-content/uploads")
    files = 0
    skipped: list[str] = []
    fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o640)
    with os.fdopen(fd, "wb") as raw, tarfile.open(fileobj=raw, mode="w:gz",
                                                   format=tarfile.PAX_FORMAT) as tar:
        if present:
            for current, dirnames, filenames in os.walk(uploads, followlinks=False):
                dirnames.sort()
                relative_dir = os.path.relpath(current, uploads)
                for name in sorted(dirnames) + sorted(filenames):
                    full = os.path.join(current, name)
                    arcname = posixpath.normpath(posixpath.join(
                        relative_dir.replace(os.sep, "/"), name))
                    info = os.lstat(full)
                    if stat.S_ISLNK(info.st_mode):
                        target = os.readlink(full)
                        if not _link_stays_inside(arcname, target):
                            skipped.append(arcname)
                            continue
                        tar.add(full, arcname=arcname, recursive=False, filter=_tar_filter)
                    elif stat.S_ISDIR(info.st_mode):
                        tar.add(full, arcname=arcname, recursive=False, filter=_tar_filter)
                    elif stat.S_ISREG(info.st_mode):
                        tar.add(full, arcname=arcname, recursive=False, filter=_tar_filter)
                        files += 1
                    else:
                        skipped.append(arcname)
    return {"file": dest.name, "sha256": sha256_file(dest), "bytes": dest.stat().st_size,
            "files": files, "skipped": skipped, "present": present}


def _link_stays_inside(member: str, target: str) -> bool:
    if not target or target.startswith("/") or "\x00" in target:
        return False
    resolved = posixpath.normpath(posixpath.join(posixpath.dirname(member), target))
    return resolved != ".." and not resolved.startswith("../") and not resolved.startswith("/")


def check_archive(archive: Path) -> list[tarfile.TarInfo]:
    """Return the archive's members, refusing any that could escape on extract."""
    seen: set[str] = set()
    links: set[str] = set()
    members = []
    try:
        with tarfile.open(archive, "r:gz") as tar:
            entries = tar.getmembers()
    except (tarfile.TarError, OSError, EOFError) as exc:
        raise DataError("archive_unreadable", f"{archive.name} is not a readable archive") from exc
    for member in entries:
        name = member.name
        parts = PurePosixPath(name).parts
        if (not name or name.startswith("/") or "\\" in name or "\x00" in name
                or ".." in parts or not parts):
            raise DataError("archive_unsafe", f"{archive.name} has an unsafe path: {name[:200]}")
        normal = posixpath.normpath(name)
        if normal in (".", "") or normal in seen:
            raise DataError("archive_unsafe", f"{archive.name} repeats or names the root: {name[:200]}")
        prefix = PurePosixPath(normal).parents
        if any(str(parent) in links for parent in prefix):
            raise DataError("archive_unsafe", f"{archive.name} writes through a link: {name[:200]}")
        if member.issym():
            if not _link_stays_inside(normal, member.linkname):
                raise DataError("archive_unsafe",
                                f"{archive.name} has a link leaving uploads: {name[:200]}")
            links.add(normal)
        elif not (member.isdir() or member.isreg()):
            raise DataError("archive_unsafe",
                            f"{archive.name} has an unsupported entry: {name[:200]}")
        seen.add(normal)
        member.name = normal
        members.append(member)
    return members


def extract_archive(archive: Path, dest: Path) -> int:
    """Extract a checked archive into a new, empty dest. Returns the file count."""
    members = check_archive(archive)
    os.mkdir(dest, 0o2775)
    root = os.path.realpath(dest)
    files = 0
    with tarfile.open(archive, "r:gz") as tar:
        for member in sorted(members, key=lambda m: (not m.isdir(), m.name)):
            target = os.path.join(dest, *PurePosixPath(member.name).parts)
            parent = os.path.dirname(target)
            os.makedirs(parent, mode=0o2775, exist_ok=True)
            if os.path.realpath(parent) != root and not os.path.realpath(parent).startswith(root + os.sep):
                raise DataError("archive_unsafe", f"{member.name[:200]} would leave the target")
            if member.isdir():
                os.makedirs(target, mode=0o2775, exist_ok=True)
            elif member.issym():
                os.symlink(member.linkname, target)
            else:
                source = tar.extractfile(member)
                if source is None:
                    raise DataError("archive_unsafe", f"{member.name[:200]} has no data")
                fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o664)
                with os.fdopen(fd, "wb") as out, source:
                    shutil.copyfileobj(source, out)
                files += 1
    return files


def _swap_uploads(uploads: Path, staged: Path) -> None:
    """Move the staged tree into place; the previous uploads go only on success."""
    old = uploads.with_name(f".sandbox-uploads-old-{uuid.uuid4().hex[:8]}")
    had = _real_dir(uploads, "uploads_unsafe", "wp-content/uploads")
    if had:
        os.rename(uploads, old)
    try:
        os.rename(staged, uploads)
    except OSError:
        if had:
            os.rename(old, uploads)
        raise
    if had:
        shutil.rmtree(old, ignore_errors=True)


def count_files(root: Path) -> int:
    if not _real_dir(root, "uploads_unsafe", str(root.name)):
        return 0
    total = 0
    for current, _dirs, filenames in os.walk(root, followlinks=False):
        for name in filenames:
            if stat.S_ISREG(os.lstat(os.path.join(current, name)).st_mode):
                total += 1
    return total


# ---------------------------------------------------------------- snapshots


def _snapshot_name(name: str) -> str:
    if not isinstance(name, str) or not SNAPSHOT_NAME_RE.fullmatch(name) or name in (".", ".."):
        raise DataError("snapshot_name_invalid",
                        "a snapshot name is 1-64 letters, digits, '.', '_', '-' or '@'")
    return name


def snapshot(client: RexClient, binding: Mapping[str, Any], wp_dir: Path, snapshot_dir: Path,
             name: str, *, db_only: bool = False, key: str | None = None,
             replace: bool = False, timeout: int = 900) -> dict:
    """Export the database (and, unless db_only, uploads) to snapshot_dir/name.

    The database export is written by ``wp db export`` inside the namespace,
    so snapshot_dir must be writable by the instance group. The manifest
    records ``coverage`` so a DB-only snapshot never reads as a full baseline.
    """
    wp_dir = _absolute(wp_dir, "wp_dir")
    snapshot_dir = _absolute(snapshot_dir, "snapshot_dir")
    name = _snapshot_name(name)
    final = snapshot_dir / name
    if os.path.lexists(final) and not replace:
        raise DataError("snapshot_exists", f"snapshot {name} exists; pass replace to overwrite it")
    if not db_only:
        _real_dir(wp_dir / "wp-content" / "uploads", "uploads_unsafe", "wp-content/uploads")
    site = verify_site(client, binding, wp_dir)
    run_key = _run_key(binding, "snapshot", key)
    # The root only lets the instance user through: it cannot rename or
    # replace a staging folder or a finished snapshot.
    os.makedirs(snapshot_dir, mode=0o2750, exist_ok=True)
    _share_with_instance(snapshot_dir, 0o2750)
    staging = snapshot_dir / f".{name}.partial-{uuid.uuid4().hex[:8]}"
    os.mkdir(staging, 0o2770)
    try:
        _share_with_instance(staging)
        _wp(client, wp_dir, f"{run_key}-export", ["db", "export", str(staging / DB_FILE)],
            timeout=timeout, code="snapshot_db_export_failed", action="wp db export",
            paths=site_php(binding))
        # Writing is done: nothing else may land in the snapshot.
        _share_with_instance(staging, 0o2750)
        db_path = staging / DB_FILE
        if os.listdir(staging) != [DB_FILE] or os.lstat(db_path).st_nlink != 1:
            raise DataError("snapshot_staging_unsafe",
                            "the snapshot staging folder holds more than the database export")
        if not db_path.is_file() or db_path.is_symlink() or db_path.stat().st_size == 0:
            raise DataError("snapshot_db_export_failed", "wp db export wrote no database file")
        manifest: dict[str, Any] = {
            "format": MANIFEST_FORMAT,
            "runtime": "rexenv",
            "name": name,
            "coverage": "db_only" if db_only else "complete",
            "site_id": site_id(binding),
            "native_name": native_name(binding),
            "canonical_url": binding.get("canonical_url"),
            "php_version": site.get("php_version"),
            "created_at": _now(),
            "db": {"file": DB_FILE, "sha256": sha256_file(db_path),
                   "bytes": db_path.stat().st_size},
            "db_sha256": None,
            "uploads": None,
            "uploads_sha256": None,
        }
        manifest["db_sha256"] = manifest["db"]["sha256"]
        if not db_only:
            uploads = archive_uploads(wp_dir / "wp-content" / "uploads", staging / UPLOADS_FILE)
            manifest["uploads"] = uploads
            manifest["uploads_sha256"] = uploads["sha256"]
        _write_json(staging / MANIFEST, manifest)
        _publish(staging, final)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return {"ok": True, "name": name, "path": str(final), "coverage": manifest["coverage"],
            "site_id": manifest["site_id"], "db_sha256": manifest["db_sha256"],
            "uploads_sha256": manifest["uploads_sha256"],
            "uploads_skipped": (manifest["uploads"] or {}).get("skipped", [])}


def _publish(staging: Path, final: Path) -> None:
    if os.path.lexists(final):
        if os.path.islink(final) or not os.path.isdir(final):
            raise DataError("snapshot_unsafe", f"{final.name} is not a snapshot directory")
        old = final.with_name(f".{final.name}.old-{uuid.uuid4().hex[:8]}")
        os.rename(final, old)
        try:
            os.rename(staging, final)
        except OSError:
            os.rename(old, final)
            raise
        shutil.rmtree(old, ignore_errors=True)
    else:
        os.rename(staging, final)


def _no_group_write(path: Path) -> None:
    """Take group and other write off a Sandbox-owned folder, without following symlinks.

    Snapshots from 7874c315e were 2770 to the instance group; once write is
    gone, site code can no longer swap files between the checks and the reads.
    """
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.geteuid():
            raise DataError("snapshot_unsafe", f"{path} is not owned by the Sandbox user")
        if info.st_mode & 0o022:
            os.fchmod(fd, stat.S_IMODE(info.st_mode) & ~0o022)
    finally:
        os.close(fd)


def load_manifest(snapshot_dir: Path, name: str) -> tuple[Path, dict]:
    """Read and check one snapshot's manifest and checksums.

    The only change it makes is taking group write off the snapshot root and
    folder before reading them.
    """
    name = _snapshot_name(name)
    folder = _absolute(snapshot_dir, "snapshot_dir") / name
    if not _real_dir(folder, "snapshot_unsafe", f"snapshot {name}"):
        raise DataError("snapshot_missing", f"no snapshot named {name}")
    _no_group_write(Path(snapshot_dir))
    _no_group_write(folder)
    path = folder / MANIFEST
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError as exc:
        raise DataError("snapshot_manifest_missing", f"snapshot {name} has no manifest") from exc
    except OSError as exc:
        raise DataError("snapshot_unsafe", f"snapshot {name} manifest is not a plain file") from exc
    with os.fdopen(fd, "rb") as handle:
        raw = handle.read(MANIFEST_MAX_BYTES + 1)
    if len(raw) > MANIFEST_MAX_BYTES:
        raise DataError("snapshot_manifest_invalid", f"snapshot {name} manifest is too large")
    try:
        manifest = json.loads(raw)
    except ValueError as exc:
        raise DataError("snapshot_manifest_invalid", f"snapshot {name} manifest is not JSON") from exc
    if (not isinstance(manifest, dict) or manifest.get("format") != MANIFEST_FORMAT
            or manifest.get("runtime") != "rexenv"
            or manifest.get("coverage") not in ("complete", "db_only")):
        raise DataError("snapshot_manifest_invalid", f"snapshot {name} manifest is not a RexEnv snapshot")
    _check_digest(folder / DB_FILE, manifest.get("db_sha256"), name, "database")
    if manifest["coverage"] == "complete":
        _check_digest(folder / UPLOADS_FILE, manifest.get("uploads_sha256"), name, "uploads")
    return folder, manifest


def _check_digest(path: Path, expected: Any, name: str, what: str) -> None:
    if not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{64}", expected):
        raise DataError("snapshot_manifest_invalid", f"snapshot {name} has no {what} checksum")
    if path.is_symlink() or not path.is_file():
        raise DataError("snapshot_incomplete", f"snapshot {name} has no {what} file")
    if sha256_file(path) != expected:
        raise DataError("snapshot_checksum_mismatch", f"snapshot {name} {what} checksum differs")


def restore(client: RexClient, binding: Mapping[str, Any], wp_dir: Path, snapshot_dir: Path,
            name: str, *, key: str | None = None, allow_other_site: bool = False,
            timeout: int = 900) -> dict:
    """Restore a snapshot: database always, uploads when the snapshot has them.

    Manifest, checksums, archive entries and the site binding are all checked
    before the database is reset. Uploads are extracted to a staging tree
    first and swapped in after the import.
    """
    wp_dir = _absolute(wp_dir, "wp_dir")
    folder, manifest = load_manifest(snapshot_dir, name)
    bound = site_id(binding)
    if manifest.get("native_name") != native_name(binding):
        raise DataError("snapshot_site_mismatch", f"snapshot {name} belongs to another site")
    if str(manifest.get("site_id")) != bound and not allow_other_site:
        raise DataError("snapshot_site_mismatch",
                        f"snapshot {name} was taken from another incarnation of this site")
    complete = manifest["coverage"] == "complete"
    content = wp_dir / "wp-content"
    uploads = content / "uploads"
    if complete:
        _real_dir(uploads, "uploads_unsafe", "wp-content/uploads")
        check_archive(folder / UPLOADS_FILE)
    verify_site(client, binding, wp_dir)
    staged = None
    if complete:
        if not _real_dir(content, "uploads_unsafe", "wp-content"):
            raise DataError("uploads_unsafe", "wp-content does not exist")
        staged = content / f".sandbox-uploads-restore-{uuid.uuid4().hex[:8]}"
        try:
            extract_archive(folder / UPLOADS_FILE, staged)
        except BaseException:
            shutil.rmtree(staged, ignore_errors=True)
            raise
    run_key = _run_key(binding, "restore", key)
    try:
        import_database(client, wp_dir, folder / DB_FILE, key=run_key, timeout=timeout,
                        paths=site_php(binding))
        if staged is not None:
            _swap_uploads(uploads, staged)
            staged = None
    finally:
        if staged is not None:
            shutil.rmtree(staged, ignore_errors=True)
    return {"ok": True, "name": manifest["name"], "coverage": manifest["coverage"],
            "site_id": bound, "db": "restored",
            "uploads": "restored" if complete else "unchanged"}


def import_database(client: RexClient, wp_dir: Path, sql: Path, *, key: str,
                    timeout: int = 900, paths: Sequence[str] = ()) -> None:
    """``wp db reset --yes`` then ``wp db import`` inside the namespace."""
    _wp(client, wp_dir, f"{key}-reset", ["db", "reset", "--yes"], timeout=timeout,
        code="restore_db_reset_failed", action="wp db reset", paths=paths)
    try:
        _wp(client, wp_dir, f"{key}-import", ["db", "import", str(sql)], timeout=timeout,
            code="restore_db_import_failed", action="wp db import", paths=paths)
    except DataError as exc:
        exc.details["database_reset"] = True
        raise


def reset(client: RexClient, binding: Mapping[str, Any], wp_dir: Path, snapshot_dir: Path, *,
          baseline_name: str = "@install", key: str | None = None, timeout: int = 900) -> dict:
    """Restore the install baseline snapshot."""
    try:
        result = restore(client, binding, wp_dir, snapshot_dir, baseline_name, key=key,
                         timeout=timeout)
    except DataError as exc:
        if exc.code == "snapshot_missing":
            raise DataError("baseline_missing",
                            f"no {baseline_name} baseline snapshot for this instance") from exc
        raise
    return {**result, "reset": True}


# ---------------------------------------------------------------- db


def _strip_sql(sql: str) -> str:
    text = re.sub(r"/\*.*?\*/", " ", sql, flags=re.DOTALL)
    text = re.sub(r"(?m)(?:--\s|#).*$", " ", text)
    return text.strip()


def classify_sql(sql: str) -> str:
    """``read``, ``write`` or ``unknown`` for one statement."""
    text = _strip_sql(sql).rstrip(";").strip()
    if not text:
        return "unknown"
    match = re.match(r"[A-Za-z]+", text)
    head = match.group(0).upper() if match else ""
    if head in WRITE_STATEMENTS:
        return "write"
    if head not in READ_STATEMENTS:
        return "unknown"
    if ";" in _without_strings(text) or _WRITE_WORDS.search(_without_strings(text)):
        return "write"
    return "read"


def _without_strings(text: str) -> str:
    return re.sub(r"'(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\"|`[^`]*`", "''", text)


def db_query(client: RexClient, binding: Mapping[str, Any], wp_dir: Path, sql: str, *,
             mutate: bool = False, key: str | None = None, timeout: int = 120) -> RunResult:
    """``wp db query`` inside the namespace. Writes need mutate=True."""
    wp_dir = _absolute(wp_dir, "wp_dir")
    if not isinstance(sql, str) or "\x00" in sql:
        raise DataError("sql_invalid", "the query must be text")
    kind = classify_sql(sql)
    if kind == "unknown":
        raise DataError("sql_unrecognized", "unrecognized statement type")
    if kind == "write" and not mutate:
        raise DataError("sql_write_refused", "this statement writes the database; pass mutate")
    verify_site(client, binding, wp_dir)
    return client.run(_run_key(binding, "db", key), wp_command(wp_dir, "db", "query", sql),
                      cwd=str(wp_dir), timeout=timeout, paths=site_php(binding))


# ---------------------------------------------------------------- logs


def _php_minor(binding: Mapping[str, Any]) -> str:
    match = PHP_MINOR_RE.fullmatch(str(binding.get("php_version") or ""))
    if not match:
        raise DataError("log_source_unavailable", "the binding has no PHP version for the php log")
    return match.group(1)


def read_logs(binding: Mapping[str, Any], log_root: Path = DEFAULT_LOG_ROOT, *,
              source: str = "nginx", lines: int = 100, max_bytes: int = 65536,
              wp_dir: Path | None = None) -> dict:
    """Bounded tail of one RexEnv log file. Never follows a symlink.

    Instance-wide sources are shared by every Sandbox site and say so.
    """
    native_name(binding)
    if source not in LOG_SOURCES:
        raise DataError("log_source_invalid",
                        f"unknown log source; use one of {', '.join(sorted(LOG_SOURCES))}")
    lines = max(1, min(5000, int(lines)))
    max_bytes = max(1, min(4 << 20, int(max_bytes)))
    if source == "wp-debug":
        if wp_dir is None:
            raise DataError("log_source_unavailable", "wp-debug needs the instance's wp_dir")
        root = _absolute(wp_dir, "wp_dir") / "wp-content"
        filename = "debug.log"
        shared = False
    else:
        root = _absolute(log_root, "log_root")
        template = LOG_SOURCES[source]
        filename = template.format(minor=_php_minor(binding)) if "{minor}" in template else template
        shared = True
    if not _real_dir(root, "log_unsafe", "the log directory"):
        return {"ok": True, "source": source, "exists": False, "shared": shared, "lines": [],
                "truncated": False}
    path = root / filename
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0))
    except FileNotFoundError:
        return {"ok": True, "source": source, "exists": False, "shared": shared, "lines": [],
                "truncated": False}
    except OSError as exc:
        if os.path.islink(path):
            raise DataError("log_unsafe", f"{filename} is a symlink; refusing to read it") from exc
        raise DataError("log_unreadable", f"{filename} is not readable") from exc
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise DataError("log_unsafe", f"{filename} is not a regular file")
        start = max(0, info.st_size - max_bytes)
        handle.seek(start)
        raw = handle.read(max_bytes)
    text = raw.decode("utf-8", errors="replace").splitlines()
    if start > 0 and text:
        text = text[1:]
    truncated = start > 0 or len(text) > lines
    return {"ok": True, "source": source, "file": str(path), "exists": True, "shared": shared,
            "lines": text[-lines:], "truncated": truncated}


# ---------------------------------------------------------------- mail


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # noqa: D401 - urllib hook
        return None


def _default_opener(request: urllib.request.Request, timeout: float):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    return opener.open(request, timeout=timeout)


def _mailpit_base(url: str) -> str:
    try:
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname or ""
        port = parts.port
        loopback = ipaddress.ip_address(host).is_loopback
    except ValueError as exc:
        raise DataError("mailpit_url_invalid", "Mailpit must be an http URL on a loopback address") from exc
    if (parts.scheme != "http" or not loopback or parts.username or parts.password
            or parts.query or parts.fragment or parts.path not in ("", "/")):
        raise DataError("mailpit_url_invalid", "Mailpit must be an http URL on a loopback address")
    netloc = f"[{host}]" if ":" in host else host
    return f"http://{netloc}:{port}" if port else f"http://{netloc}"


def _mailpit_get(url: str, *, timeout: float, max_bytes: int,
                 opener: Callable[..., Any] | None) -> dict:
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        response = (opener or _default_opener)(request, timeout)
    except urllib.error.HTTPError as exc:
        raise DataError("mailpit_http_error", f"Mailpit answered HTTP {exc.code}",
                        details={"status": exc.code}) from exc
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        raise DataError("mailpit_unreachable", "Mailpit is not reachable on the forwarded port") from exc
    with response:
        status = getattr(response, "status", None) or response.getcode()
        raw = response.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise DataError("mailpit_reply_too_large", f"Mailpit replied with more than {max_bytes} bytes")
    if status != 200:
        raise DataError("mailpit_http_error", f"Mailpit answered HTTP {status}",
                        details={"status": status})
    try:
        body = json.loads(raw.decode("utf-8"))
    except ValueError as exc:
        raise DataError("mailpit_bad_reply", "Mailpit did not return JSON") from exc
    return {"ok": True, "status": status, "body": body}


def mail_list(mailpit_url: str = DEFAULT_MAILPIT_URL, *, limit: int = 50, timeout: float = 10,
              opener: Callable[..., Any] | None = None, max_bytes: int = 2 << 20) -> dict:
    """Recent messages from the instance's Mailpit (``/api/v1/messages``)."""
    base = _mailpit_base(mailpit_url)
    limit = max(1, min(500, int(limit)))
    return _mailpit_get(f"{base}/api/v1/messages?limit={limit}", timeout=timeout,
                        max_bytes=max_bytes, opener=opener)


def mail_get(message_id: str, mailpit_url: str = DEFAULT_MAILPIT_URL, *, timeout: float = 10,
             opener: Callable[..., Any] | None = None, max_bytes: int = 8 << 20) -> dict:
    """One message from the instance's Mailpit (``/api/v1/message/<id>``)."""
    base = _mailpit_base(mailpit_url)
    if not isinstance(message_id, str) or not MESSAGE_ID_RE.fullmatch(message_id):
        raise DataError("mail_id_invalid", "a message id is 1-64 letters, digits, '-' or '_'")
    return _mailpit_get(f"{base}/api/v1/message/{message_id}", timeout=timeout,
                        max_bytes=max_bytes, opener=opener)


# ---------------------------------------------------------------- constants and licensing


def _php_literal(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float) and value == value and value not in (float("inf"), float("-inf")):
        return repr(value)
    raise DataError("constant_value_invalid", "a raw constant must be a bool, int, float or None")


def apply_wp_constants(client: RexClient, binding: Mapping[str, Any], wp_dir: Path,
                       constants: Mapping[str, Any], *, key: str | None = None,
                       timeout: int = 120) -> dict:
    """Write literal constants into wp-config.php with ``wp config set``.

    Strings go in as ``--type=constant`` strings; bool, int, float and None
    as ``--raw`` PHP literals. Errors name the constant, never its value.
    The value is a command argument, so it is visible to the host's process
    list while wp-cli runs, as it is for the Docker OpenLiteSpeed path.
    """
    wp_dir = _absolute(wp_dir, "wp_dir")
    planned: list[tuple[str, list[str], str]] = []
    for name, value in constants.items():
        if not isinstance(name, str) or not CONSTANT_RE.fullmatch(name):
            raise DataError("constant_name_invalid", "a constant name is A-Z, 0-9 and _")
        if isinstance(value, str):
            if "\x00" in value or value.startswith("-"):
                raise DataError("constant_value_invalid",
                                f"{name} cannot be passed to wp config set as given")
            planned.append((name, [value, "--type=constant"], value))
        else:
            planned.append((name, [_php_literal(value), "--raw", "--type=constant"], ""))
    if not planned:
        return {"ok": True, "set": []}
    verify_site(client, binding, wp_dir)
    run_key = _run_key(binding, "config", key)
    paths = site_php(binding)
    done = []
    for index, (name, tail, secret) in enumerate(planned):
        result = client.run(f"{run_key}-{index}", wp_command(wp_dir, "config", "set", name, *tail),
                            cwd=str(wp_dir), timeout=timeout, paths=paths)
        if result.returncode != 0:
            raise DataError("constant_set_failed",
                            f"wp config set {name} failed (exit {result.returncode}): "
                            f"{_tail(result.stderr or result.stdout, [secret])}",
                            details={"set": done})
        done.append(name)
    return {"ok": True, "set": done}


def write_licensing_muplugin(wp_dir: Path, filename: str, payload: Mapping[str, Any]) -> dict:
    """Write a JSON state file into wp-content/mu-plugins, group-readable only.

    Written atomically with mode 0640 and never through a symlink; PHP in the
    instance reads it through the shared group.
    """
    wp_dir = _absolute(wp_dir, "wp_dir")
    if not isinstance(filename, str) or not MUPLUGIN_FILE_RE.fullmatch(filename):
        raise DataError("muplugin_name_invalid", "a mu-plugin state file is a plain *.json name")
    if not isinstance(payload, Mapping):
        raise DataError("muplugin_payload_invalid", "the payload must be a mapping")
    content = wp_dir / "wp-content"
    if not _real_dir(content, "muplugin_unsafe", "wp-content"):
        raise DataError("muplugin_unsafe", "wp-content does not exist")
    mu_dir = content / "mu-plugins"
    if not _real_dir(mu_dir, "muplugin_unsafe", "wp-content/mu-plugins"):
        os.mkdir(mu_dir, 0o2775)
    target = mu_dir / filename
    if os.path.islink(target):
        raise DataError("muplugin_unsafe", f"{filename} is a symlink; refusing to replace it")
    try:
        _write_json(target, dict(payload), mode=0o640)
    except (TypeError, ValueError) as exc:
        raise DataError("muplugin_payload_invalid", "the payload is not JSON-serialisable") from exc
    return {"ok": True, "path": str(target), "mode": "0640"}


__all__ = [
    "DataError", "DEFAULT_LOG_ROOT", "DEFAULT_MAILPIT_URL", "LOG_SOURCES", "RexError",
    "apply_wp_constants", "archive_uploads", "check_archive", "classify_sql", "count_files",
    "db_query", "extract_archive", "import_database", "load_manifest", "mail_get", "mail_list",
    "native_name", "read_logs", "reset", "restore", "sha256_file", "site_id", "snapshot",
    "verify_site", "wp_command", "write_licensing_muplugin",
]
