"""Shared host reclaim guard and a read-only host-apply lock probe (spec 057).

Every reclaiming path on a host ends in the shipped probe's ``reclaim``
action, which takes this guard before its first manifest write.  The probe
program is self-contained, so it carries its own copy of the flock code and of
the paths below; ``tests/test_host_reclaim_guard.py`` keeps them in lockstep
with this module and with the apply transactions that own the lock files.

The apply locks are only probed, never taken: host apply is not changed.
"""

from __future__ import annotations

from contextlib import contextmanager
import errno
import fcntl
import json
import math
import os
from pathlib import Path
import re
import stat
import time
from typing import Iterator, Sequence

# Literal copies of the lock files held by host apply transactions: Caddy
# hosting (sandbox/commands/hosting.py), the nginx edge
# (sandbox/hosting/front_door/nginx.py) and the Docker address pool
# (sandbox/core/_remote.py).  Duplicated, not imported, because those modules
# are owned elsewhere and the probe program cannot import them.
APPLY_TRANSACTION_LOCKS = (
    "/run/lock/sandbox-hosting-caddy.lock",
    "/run/lock/sandbox-edge-nginx.lock",
    "/run/lock/sandbox-docker-pool.lock",
)
# Reclaim also waits out a running recreate, which holds the compose-publish
# lock (sandbox/commands/hosting.py _COMPOSE_PUBLISH_LOCK_PATH) but no edge
# lock. Tailnet-name changes use APPLY_TRANSACTION_LOCKS alone: a recreate must
# not block them.
RECLAIM_BLOCKING_LOCKS = APPLY_TRANSACTION_LOCKS + (
    "/run/lock/sandbox-hosting-compose-publish.lock",
)
GUARD_NAME = "reclaim-host.lock"
# An exclusive holder writes one small JSON record into the guard file and
# clears it before release: its holder kind, pid and start time, never a path
# or a secret.  A refused publisher reads it to name who holds the guard.  The
# probe program carries its own copy of the writer (parity-tested).
HOLDER_KIND = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
HOLDER_RECORD_LIMIT = 256
_POLL_SECONDS = 0.05


def host_runtime() -> Path:
    """Return the runtime root exactly as the shipped probe computes it."""
    home = os.environ.get("SANDBOX_HOME") or str(Path.home() / "sandbox")
    return Path(home).resolve() / "runtime"


def reclaim_guard_path(runtime: Path | None = None) -> Path:
    return Path(runtime or host_runtime()) / "resources" / GUARD_NAME


def write_holder_record(descriptor: int, holder: str) -> None:
    """Replace the guard file's content with this exclusive holder's record."""
    if not HOLDER_KIND.fullmatch(holder):
        holder = "host_reclaim"
    record = json.dumps({"holder": holder, "pid": os.getpid(),
                         "started_at": round(time.time(), 3)},
                        separators=(",", ":")).encode()
    try:
        os.ftruncate(descriptor, 0)
        os.pwrite(descriptor, record, 0)
    except OSError:
        pass


def clear_holder_record(descriptor: int) -> None:
    try:
        os.ftruncate(descriptor, 0)
    except OSError:
        pass


@contextmanager
def try_reclaim_guard(*, runtime: Path | None = None, shared: bool = False,
                      holder: str = "host_reclaim",
                      wait_seconds: float = 0.0) -> Iterator[bool]:
    """Take the guard without blocking; yield whether it was acquired.

    A guard file that cannot be opened safely (a symlink, another owner, not a
    regular file) yields ``False``: the caller treats it as busy and removes
    nothing.  ``wait_seconds`` polls a held guard for that long before giving
    up; a reclaim releases it between checkouts, so a publisher that polls gets
    in at the next gap.  An exclusive holder records ``holder`` (a short kind
    such as ``checkout_reclaim``), its pid and start time in the file and
    clears them before release.
    """
    path = reclaim_guard_path(runtime)
    descriptor = -1
    acquired = False
    try:
        try:
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            descriptor = os.open(
                str(path), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600,
            )
            state = os.fstat(descriptor)
            if (stat.S_ISREG(state.st_mode) and state.st_uid == os.getuid()
                    and not stat.S_IMODE(state.st_mode) & 0o077):
                mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
                deadline = time.monotonic() + max(0.0, float(wait_seconds or 0))
                while True:
                    try:
                        fcntl.flock(descriptor, mode | fcntl.LOCK_NB)
                    except BlockingIOError:
                        if time.monotonic() >= deadline:
                            raise
                        time.sleep(_POLL_SECONDS)
                        continue
                    break
                acquired = True
                if not shared:
                    write_holder_record(descriptor, holder)
        except OSError:
            acquired = False
        yield acquired
    finally:
        if descriptor >= 0:
            if acquired and not shared:
                clear_holder_record(descriptor)
            os.close(descriptor)


def read_holder(runtime: Path | None = None, *, now: float | None = None) -> dict | None:
    """The current exclusive holder's record, or None; never raises.

    Best effort and bounded: an absent, empty, oversized, malformed or stale
    record (its pid no longer runs) gives None.  Only the holder kind, pid and
    age in whole seconds are returned.
    """
    try:
        descriptor = os.open(str(reclaim_guard_path(runtime)),
                             os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        state = os.fstat(descriptor)
        if not stat.S_ISREG(state.st_mode) or state.st_uid != os.getuid():
            return None
        raw = os.pread(descriptor, HOLDER_RECORD_LIMIT + 1, 0)
    except OSError:
        return None
    finally:
        os.close(descriptor)
    if not raw or len(raw) > HOLDER_RECORD_LIMIT:
        return None
    try:
        record = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(record, dict):
        return None
    holder, pid, started = record.get("holder"), record.get("pid"), record.get("started_at")
    if (not isinstance(holder, str) or not HOLDER_KIND.fullmatch(holder)
            or type(pid) is not int or pid <= 0
            or type(started) not in (int, float) or not math.isfinite(started)):
        return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return None
    except OSError:
        pass  # alive but owned by someone else
    current = time.time() if now is None else now
    return {"holder": holder, "pid": pid, "age_seconds": max(0, int(current - started))}


def describe_holder(runtime: Path | None = None, *, now: float | None = None) -> str | None:
    """``held by <kind> pid=<pid> for <n>s``, or None when no holder is known."""
    record = read_holder(runtime, now=now)
    if record is None:
        return None
    return (f"held by {record['holder']} pid={record['pid']} "
            f"for {record['age_seconds']}s")


def _held_exclusive(path: str | os.PathLike, *, owner_only: bool = False) -> bool:
    """True when ``path`` is flocked exclusively right now; never creates it.

    Probed with ``LOCK_SH | LOCK_NB`` and released immediately. A missing file,
    or one this user cannot open, is reported as not held. ``owner_only`` also
    skips a file that is not a regular file this user owns.
    """
    try:
        descriptor = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return False
    try:
        if owner_only:
            state = os.fstat(descriptor)
            if not stat.S_ISREG(state.st_mode) or state.st_uid != os.getuid():
                return False
        fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except OSError as exc:
        return exc.errno in {errno.EWOULDBLOCK, errno.EAGAIN}
    else:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        return False
    finally:
        os.close(descriptor)


def apply_transaction_active(paths: Sequence[str | os.PathLike] = RECLAIM_BLOCKING_LOCKS) -> bool:
    """Return True when any host-apply transaction lock is currently held.

    A missing file means no transaction has run since boot. A file this user
    cannot open cannot be probed and is reported as not held; apply
    transactions create these files world-readable.
    """
    return any(_held_exclusive(path) for path in paths)


COMPOSE_PUBLISH_LOCK = RECLAIM_BLOCKING_LOCKS[-1]
# One file per hosted target while an apply, edge recovery or destroy runs
# (sandbox/hosting/target_lease.py lease_path); released by deleting it.
_TARGET_LEASE = re.compile(r"host-apply-(?P<target>[A-Za-z0-9][A-Za-z0-9._-]{0,200})\.lease\Z")


def _target_leases(sandbox_home: Path) -> list[dict]:
    try:
        entries = sorted(os.scandir(sandbox_home / ".sandbox"), key=lambda entry: entry.name)
    except OSError:
        return []
    leases = []
    for entry in entries:
        match = _TARGET_LEASE.fullmatch(entry.name)
        if not match or not entry.is_file(follow_symlinks=False):
            continue
        since = None
        try:
            with open(entry.path, encoding="utf-8", errors="replace") as handle:
                fields = handle.readline(256).split()
            if len(fields) >= 3 and fields[2].isdigit():
                since = int(fields[2])
        except OSError:
            pass
        leases.append({"target": match.group("target"), "since": since})
    return leases


def host_activity(runtime: Path | None = None) -> dict:
    """A read-only snapshot of the Sandbox work running on this host now.

    ``apply_in_progress``: an apply transaction lock is held, or a target lease
    exists (an apply, edge recovery or destroy holds one for its whole run).
    ``recreate_in_progress``: the compose-publish lock is held.
    ``reclaim_in_progress``: a reclaim holds the host reclaim guard exclusively.
    Nothing is created, taken or waited for; the answer can change at once.
    """
    runtime = Path(runtime or host_runtime())
    leases = _target_leases(runtime.parent)
    apply = apply_transaction_active(APPLY_TRANSACTION_LOCKS) or bool(leases)
    recreate = _held_exclusive(COMPOSE_PUBLISH_LOCK)
    reclaim = _held_exclusive(reclaim_guard_path(runtime), owner_only=True)
    return {"busy": apply or recreate or reclaim, "apply_in_progress": apply,
            "recreate_in_progress": recreate, "reclaim_in_progress": reclaim,
            "target_leases": leases}


__all__ = [
    "APPLY_TRANSACTION_LOCKS",
    "RECLAIM_BLOCKING_LOCKS",
    "GUARD_NAME",
    "apply_transaction_active",
    "clear_holder_record",
    "describe_holder",
    "host_activity",
    "host_runtime",
    "read_holder",
    "reclaim_guard_path",
    "try_reclaim_guard",
    "write_holder_record",
]
