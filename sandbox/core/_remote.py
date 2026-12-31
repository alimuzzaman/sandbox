"""Remote VPS hosting for sandbox instances (spec 014).

Lets a developer register an already-running VPS they manage themselves, provision
it with one command, and deploy their current local project state to it on demand
(git push + a replace-not-stack uncommitted-diff apply -- never a continuous sync
daemon). See docs/remote-hosting.md and specs/014-remote-vps-hosting/ for the full
design; docs/remote-hosting-prd.md is the deeper feasibility research this was built
from.

Per-machine config lives in the gitignored secret store (`sandbox.local.yml` under
$SANDBOX_HOME), the same store that already holds the snapshot-bridge token and
pro-license keys. Layout:

    remotes:
      myvps:
        ssh: "ubuntu@203.0.113.10"
        provider: "contabo"                            # descriptive lowercase slug
        control_transport: "https"                     # https (default) or tailscale
        control_url: "https://sandbox.example.com"      # recorded by `provision`
        tailscale_host: "myvps.tailnet-name.ts.net"     # only for tailscale mode
        mcp_port: 9174                                  # recorded by `provision`
        bearer_token: "<secret, never echoed>"         # minted by `provision`
        provisioned: false

Key architectural decision (see research.md): each machine's own
$SANDBOX_HOME/runtime/registry.json is independently authoritative for that
machine's instances. There is no shared registry field describing "this instance
lives on myvps" -- a remote instance is reached by calling the same tool names
against a SECOND, separately registered MCP server (`sandbox-<remote-name>`), not
by a field on a shared record. This module only tracks how to REACH a remote and
whether it's provisioned -- never what instances it has.
"""
from __future__ import annotations
import os
import io
import re
import secrets
import shlex
import posixpath
import random
import json
import hashlib
import ipaddress
import math
from datetime import datetime, timezone
import functools
import http.client
import socket
import ssl
import urllib.error
import urllib.request
import subprocess
import sys
import tempfile
import time
import threading
import selectors
import tarfile
import fcntl
import stat
import contextvars
import contextlib
from contextlib import contextmanager
from pathlib import PurePosixPath
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from sandbox.core import *  # noqa: F401,F403
from sandbox.core import _ssh_connection
from sandbox.core._config import _local_yaml, _write_local_yaml
from sandbox.core._paths import RUNTIME_DIR
from sandbox.services.redaction import redact_structure, redact_text
from sandbox.services.runtime_revision import runtime_revision, runtime_revision_sources

_NAME_RE = re.compile(r"[a-z0-9][a-z0-9_-]*")
_REMOTE_SERVICE_PROBE_STATES = frozenset({"complete", "partial", "unavailable"})
_REMOTE_SERVICE_PROBE_ERRORS = frozenset({
    "remote_service_probe_timeout", "remote_service_probe_transport_failed",
    "remote_service_probe_output_missing", "remote_service_probe_output_invalid",
    "remote_service_probe_unavailable", "systemd_unavailable",
    "timeout_command_unavailable", "systemctl_probe_timeout",
    "systemctl_probe_unavailable", "systemctl_probe_incomplete",
    "loginctl_probe_timeout", "loginctl_probe_unavailable",
})

# macOS writes AppleDouble metadata alongside files when a checkout is copied
# through a filesystem that cannot carry the resource fork.  These files are
# never intended project input.  Keep this policy deliberately narrow: only a
# basename beginning with ``._`` is a sidecar; ordinary dotfiles (including
# ``.env``) remain transfer eligible.
_APPLEDOUBLE_BASENAME_PREFIX = "._"
_APPLEDOUBLE_TAR_EXCLUDE_PATTERNS = ("._*", "*/._*")
_NETWORK_CAPACITY_MAX_TIMEOUT_SECONDS = 300
REMOTE_PUSH_TIMEOUT_DEFAULT_SECONDS = 120
REMOTE_PUSH_TIMEOUT_MAX_SECONDS = 3600
REMOTE_REACHABILITY_CONNECT_TIMEOUT_SECONDS = 15
REMOTE_REACHABILITY_TIMEOUT_SECONDS = 20
REMOTE_RESET_TIMEOUT_SECONDS = 120
REMOTE_RESET_KILL_GRACE_SECONDS = 15
REMOTE_RESET_CLIENT_TIMEOUT_SECONDS = (
    REMOTE_RESET_TIMEOUT_SECONDS + REMOTE_RESET_KILL_GRACE_SECONDS + 15
)


class RemotePushTimeout(RuntimeError):
    """Safe, command-free failure for a timed-out source push."""

    error_code = "remote_push_timeout"
    code = error_code  # The hosting envelope reads ``code``.

    def __init__(self, timeout_seconds: int, *, sent: str | None = None,
                 raise_with: str | None = None, inspect: bool = True) -> None:
        self.timeout_seconds = timeout_seconds
        self.sent = sent
        self.raise_with = raise_with
        self.detail = {"timeout_seconds": timeout_seconds, "sent": sent}
        super().__init__("; ".join(part for part in (
            f"git push to remote timed out after {timeout_seconds} seconds",
            f"Git had sent {sent}" if sent else "",
            push_limit_advice(timeout_seconds, raise_with),
            "inspect the remote deployment state before retrying" if inspect else "",
        ) if part))

    def advised(self, raise_with: str) -> "RemotePushTimeout":
        """The same failure, naming the option of the command that ran the push."""
        return type(self)(self.timeout_seconds, sent=self.sent, raise_with=raise_with)

    def without_inspection(self) -> "RemotePushTimeout":
        """The same failure, for a caller that proved its deployment unchanged."""
        return type(self)(self.timeout_seconds, sent=self.sent, raise_with=self.raise_with, inspect=False)


class RemotePushNoTime(RuntimeError):
    """The durable job ends before a push and its report could; nothing was sent."""

    error_code = "remote_push_no_time_left"
    code = error_code

    def __init__(self, remaining_seconds: int, needed_seconds: int = 0) -> None:
        self.detail = {"remaining_seconds": remaining_seconds}
        super().__init__(
            f"the source was not sent: this job ends in {remaining_seconds} seconds, which leaves no time "
            "for a push" + (f" and the steps around it (more than {needed_seconds} seconds)" if needed_seconds else "")
            + "; start the job again with a longer `--timeout SECONDS`")


def push_limit_advice(timeout_seconds: int | None, raise_with: str | None) -> str:
    """How to get past a push limit: the option that raises it, up to the maximum."""
    if timeout_seconds is not None and timeout_seconds >= REMOTE_PUSH_TIMEOUT_MAX_SECONDS:
        return ("this is the longest push limit, so make the push smaller, for example by "
                "keeping large files out of Git")
    if not raise_with:
        return ""
    return f"raise the limit with `{raise_with}` (at most {REMOTE_PUSH_TIMEOUT_MAX_SECONDS})"


class RemoteHomeResolutionTimeout(RuntimeError):
    """Safe failure when deploy preflight cannot resolve the remote home."""

    error_code = "remote_home_resolution_timeout"

    def __init__(self, timeout_seconds: int, *, attempts: int = 1,
                 cause: str | None = None) -> None:
        self.timeout_seconds = timeout_seconds
        self.attempts = attempts
        # A fixed label (see _TRANSIENT_SSH_FAILURES), never raw ssh stderr.
        self.cause = cause
        tries = f" on each of {attempts} attempts" if attempts > 1 else ""
        if cause is None:
            message = ("remote Sandbox home resolution timed out after "
                       f"{timeout_seconds} seconds{tries}")
        else:
            message = f"remote Sandbox home resolution failed{tries}: {cause}"
        super().__init__(message + "; no deploy mutation was attempted")


class RemoteHostKeyRejected(RuntimeError):
    """SSH refused the remote's host key, so no retry can work."""

    error_code = "remote_host_key_rejected"
    retryable = False

    def __init__(self) -> None:
        super().__init__(
            "SSH does not trust this remote's host key: it is unknown or it changed. Ask the server's "
            "operator to confirm the key, then update known_hosts. A retry cannot help")


class RemoteHomeUnresolved(RuntimeError):
    """The server answered, but not with a usable Sandbox home. Nothing ran there."""

    error_code = "remote_home_unresolved"
    retryable = False


class RemoteHomeInvalid(ValueError):
    """The server named a Sandbox home that is not one plain absolute path."""

    error_code = "remote_home_invalid"
    retryable = False

    def __init__(self) -> None:
        super().__init__(
            "resolved remote Sandbox home is invalid: it must be one absolute path. Check "
            "SANDBOX_HOME on the server, and that its shell profile prints nothing")


class RemotePushFailed(RuntimeError):
    """Git could not push the source to the server."""

    error_code = "remote_push_failed"


class DirtyOverlayRefused(ValueError):
    """An uncommitted change that a deploy cannot carry; refused before the upload.

    The message starts with "dirty deployment identity": callers match it.
    """

    error_code = "dirty_overlay_unsupported"
    retryable = False

    def __init__(self, problem: str, path: str | None = None) -> None:
        where = "" if path is None else f": {path!r}"
        super().__init__(
            f"dirty deployment identity {problem}{where}; commit the change, or remove "
            "the file or add it to .gitignore, then retry")


class SourceNotGitCheckout(RuntimeError):
    """A remote deploy source that is not a git checkout with a commit.

    Raised before any remote call when the caller checks first, so nothing was
    transferred. A ``RuntimeError`` so older callers that match on the plain
    message keep working.
    """

    error_code = "source_not_git_checkout"
    hint = ("run `git init` and commit in that directory, pass --project-dir "
            "for a git checkout, or use --local")
    # Fixed text for envelopes that must not name the local path.
    public_message = (
        "the project directory is not a Git checkout with a commit; remote jobs "
        "push committed source. Run `git init` and commit, or use --local"
    )

    def __init__(self, project_dir) -> None:
        self.project_dir = str(project_dir)
        super().__init__(
            f"{self.project_dir} is not a git checkout with a commit -- remote "
            "deploys push committed source; run `git init` and commit, or use --local"
        )

    alternative = ""

    def offer_current_files(self, remote: str | None) -> None:
        """Name the ways to run a command without a Git checkout too."""
        self.alternative = ("; to run a command in a container with these files, use "
                            f"`{current_files_command(remote)}`, which needs no Git; for a command "
                            "that needs no project files, add --no-source to `sb job-start`")

    def detail(self) -> dict:
        return {"project_dir": self.project_dir, "hint": self.hint + self.alternative,
                "bytes_transferred": 0}

    def payload(self, *, remote: str | None = None,
                operation: str = "job-start") -> dict:
        """The CLI ``--json`` refusal envelope: definite, nothing staged."""
        return {
            "ok": False, "status": "refused", "code": self.error_code,
            "retryable": False, "operation": operation, "acceptance": None,
            "target": {"kind": "remote", "remote": remote},
            "error": str(self), **self.detail(),
        }


def require_git_checkout(project_dir) -> None:
    """Raise ``SourceNotGitCheckout`` naming ``project_dir`` exactly as given.

    A missing directory is left to the caller (deploy keeps its admission-first
    order for it). Git may answer from an enclosing checkout; that is the
    checkout a deploy of this directory would push.
    """
    path = Path(project_dir).expanduser()
    if not path.is_dir():
        return
    res = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", "HEAD^{commit}"],
        cwd=str(path), env=git_environment(), capture_output=True, text=True,
        check=False,
    )
    if res.returncode != 0 or not (res.stdout or "").strip():
        raise SourceNotGitCheckout(project_dir)


class RemoteBranchDiverged(RuntimeError):
    """Safe, actionable failure when the managed remote branch moved ahead.

    Deploy is intentionally one-way and never force-pushes a remote branch.
    Keeping this as a distinct exception lets the CLI/MCP caller choose the
    explicit reconciliation workflow without exposing Git's remote command or
    accidentally treating the refusal as an unknown transport failure.
    """

    error_code = "remote_branch_diverged"

    def __init__(self) -> None:
        super().__init__(
            "remote deploy branch diverged; no branch update was applied; "
            "inspect the remote branch and explicitly reconcile it before "
            "retrying (force-push is disabled)"
        )


def _is_remote_branch_diverged(result) -> bool:
    """Recognize Git's non-fast-forward rejection without trusting raw output."""
    value = (
        getattr(result, "stderr", "") or getattr(result, "stdout", "") or ""
    )
    if isinstance(value, bytes):
        value = value.decode("utf-8", errors="replace")
    text = str(value).lower()
    return any(pattern in text for pattern in (
        "non-fast-forward",
        "fetch first",
        "remote contains work that you do not have locally",
    ))


# Git's receive-pack reports these when another push holds or just moved the
# same ref. They are contention, not refusal: a short retry either succeeds
# or turns into an ordinary result (up to date, or non-fast-forward).
_REF_LOCK_PATTERNS = ("cannot lock ref", "reference already exists", "failed to lock")
# Git prints "cannot lock ref" for a branch namespace collision too ('topic'
# against an existing 'topic/sub', or the reverse). That refusal is
# permanent: no retry can succeed and no other ref may stand in for it.
_REF_NAMESPACE_COLLISION_PATTERNS = (
    "exists; cannot create", "cannot create 'refs/", "directory not empty",
    "is a directory", "not a directory", "non-empty directory", "blocking reference",
)
_PUSH_REF_LOCK_ATTEMPTS = 5
_PUSH_REF_LOCK_BASE_DELAY = 0.2
_PUSH_REF_LOCK_MAX_DELAY = 3.0


def _is_ref_lock_contention(result) -> bool:
    """Recognize a ref-lock race in a failed push; other failures do not match.

    A branch namespace collision is a permanent refusal, not a race, even
    though Git words it as "cannot lock ref".
    """
    if getattr(result, "returncode", 0) == 0:
        return False
    parts = []
    for name in ("stderr", "stdout"):
        value = getattr(result, name, "") or ""
        if isinstance(value, bytes):
            value = value.decode("utf-8", errors="replace")
        parts.append(str(value))
    text = "\n".join(parts).lower()
    if any(pattern in text for pattern in _REF_NAMESPACE_COLLISION_PATTERNS):
        return False
    return any(pattern in text for pattern in _REF_LOCK_PATTERNS)


def normalize_remote_push_timeout(value: object) -> int:
    """Validate one bounded local Git-push timeout in seconds."""
    if (type(value) is not int
            or not 1 <= value <= REMOTE_PUSH_TIMEOUT_MAX_SECONDS):
        raise ValueError(
            "remote push timeout must be an integer from 1 to "
            f"{REMOTE_PUSH_TIMEOUT_MAX_SECONDS} seconds"
        )
    return value


def remote_push_timeout_for_deadline(value: object) -> int:
    """Derive a push budget from a job deadline without allowing an unbounded wait."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return REMOTE_PUSH_TIMEOUT_DEFAULT_SECONDS
    return normalize_remote_push_timeout(min(
        REMOTE_PUSH_TIMEOUT_MAX_SECONDS,
        max(REMOTE_PUSH_TIMEOUT_DEFAULT_SECONDS, value),
    ))


# Left of a job's time for reporting a push timeout before the job itself ends;
# a quarter of what is left when that is less, but always a second.
_PUSH_JOB_RESERVE_SECONDS = 60


def remote_push_timeout_for_current_job(keep_seconds: int = 0) -> int | None:
    """The push budget left in the durable job this process runs in, else None.

    Read it right before the push: it is always less than the time the job has
    left then, so the push reports its own timeout before the job is stopped.
    Raises ``RemotePushNoTime`` when that leaves nothing for the push, or when
    only ``keep_seconds`` are left, which the caller needs to undo its work.
    """
    if not os.environ.get("SANDBOX_DURABLE_JOB_ID"):
        return None
    from sandbox.jobs.owner_evidence import current_job_remaining_seconds
    remaining = current_job_remaining_seconds(RUNTIME_DIR / "jobs" / "registry.sqlite3")
    if remaining is None:
        return None
    reserve = max(keep_seconds, min(_PUSH_JOB_RESERVE_SECONDS, max(1, -(-remaining // 4))))
    if remaining <= reserve:
        raise RemotePushNoTime(remaining, keep_seconds)
    return min(REMOTE_PUSH_TIMEOUT_MAX_SECONDS, remaining - reserve)


def current_files_command(remote_name: str | None = None) -> str:
    """The command that sends the files as they are, without Git or its history."""
    return f"sb run --remote {remote_name or 'NAME'} --project-dir DIR -- COMMAND"


_CHANGED_FILES_SHOWN = 5


def changed_files_text(porcelain: str = "", *, diff_text: str = "", untracked=()) -> str:
    """`` (changed: a, b and 3 more)`` for a dirty-checkout refusal, or nothing.

    Takes what the refusing check already read: ``git status --porcelain``
    output, or the pair from ``capture_uncommitted``.
    """
    names = [line[3:].strip() for line in str(porcelain or "").splitlines()]
    names += re.findall(r"^diff --git a/.* b/(.+)$", diff_text or "", re.MULTILINE)
    names = ["".join(char if char.isprintable() else "?" for char in name[:200])
             for name in (*names, *untracked) if name]
    if not names:
        return ""
    more = len(names) - _CHANGED_FILES_SHOWN
    return (" (changed: " + ", ".join(names[:_CHANGED_FILES_SHOWN])
            + (f" and {more} more" if more > 0 else "") + ")")


def is_appledouble_basename(value: str | os.PathLike) -> bool:
    """Return whether ``value`` has an AppleDouble sidecar basename.

    The check is intentionally basename-only.  A path such as ``.env`` or
    ``nested/.config`` is ordinary project input, while ``nested/._metadata``
    is excluded regardless of its parent directory.
    """
    if isinstance(value, (str, os.PathLike)):
        name = PurePosixPath(os.fspath(value)).name
    else:
        return False
    return name.startswith(_APPLEDOUBLE_BASENAME_PREFIX)


def filter_appledouble_paths(paths):
    """Return ``(kept, skipped_count)`` for an iterable of relative paths.

    No skipped path is retained for later command construction, and the count
    is the only diagnostic datum callers should expose.
    """
    kept = []
    skipped = 0
    for value in paths:
        if is_appledouble_basename(value):
            skipped += 1
        else:
            kept.append(value)
    return kept, skipped


def appledouble_tar_exclude_patterns() -> tuple[str, ...]:
    """Patterns covering ``._*`` basenames at the archive root and below it."""
    return _APPLEDOUBLE_TAR_EXCLUDE_PATTERNS


def count_appledouble_files(root: str | Path, *, excluded_roots=()) -> int:
    """Count sidecar entries that a runtime archive would otherwise include.

    ``excluded_roots`` contains project-relative directory/file names already
    omitted by the archive.  This helper never returns paths or reads file
    contents; it exists solely for a safe count-only operator diagnostic.
    """
    root = Path(root)
    if not root.is_dir():
        return 0
    excluded = []
    for value in excluded_roots:
        if not isinstance(value, str) or not value:
            continue
        candidate = PurePosixPath(value)
        if candidate.is_absolute() or ".." in candidate.parts:
            continue
        excluded.append(candidate)
    count = 0
    try:
        entries = root.rglob("*")
        for entry in entries:
            try:
                relative = PurePosixPath(entry.relative_to(root).as_posix())
            except (OSError, ValueError):
                continue
            if not is_appledouble_basename(relative):
                continue
            if any(relative == prefix or prefix in relative.parents for prefix in excluded):
                continue
            count += 1
    except OSError:
        # A diagnostic must never make an otherwise valid upload fail.  Tar is
        # still authoritative for transfer success/failure below.
        return 0
    return count


def emit_appledouble_skip_diagnostic(count: int, *, context: str) -> None:
    """Emit a bounded count-only sidecar diagnostic without path disclosure."""
    if isinstance(count, bool) or not isinstance(count, int) or count <= 0:
        return
    labels = {
        "dirty-overlay": "dirty overlay",
        "runtime-source": "runtime source upload",
    }
    label = labels.get(context, "remote transfer")
    print(
        f"{label}: skipped {count} macOS AppleDouble sidecar(s)",
        file=sys.stderr,
    )

# OpenSSH multiplexing removes the repeated TCP/KEX/authentication cost while
# still keeping each command a separately isolated SSH session. Ten minutes is
# long enough to cover a deploy/provision workflow without leaving an idle
# authenticated connection indefinitely (the same bounded pattern commonly
# used by Ansible's native OpenSSH transport).
_CONTROL_PERSIST_SECONDS = 600


def _remote_block() -> dict:
    """The `remotes:` mapping from sandbox.local.yml (empty if unset)."""
    return dict((_local_yaml().get("remotes") or {}))


def _write_remote_block(block: dict) -> None:
    """Persist the `remotes:` mapping back into sandbox.local.yml, preserving
    the rest of the file. Mirrors _licensing.py's _write_licensing_block."""
    local = _local_yaml()
    if block:
        local["remotes"] = block
    else:
        local.pop("remotes", None)
    _write_local_yaml(local)


def validate_remote_name(name: str) -> str:
    """Same character class as sandbox_core._project_slug: lowercase letters,
    numbers, hyphen, underscore. Raises ValueError -- callers die() with an
    actionable message, this module never guesses or truncates a bad name."""
    name = (name or "").strip()
    if not _NAME_RE.fullmatch(name):
        raise ValueError(
            f"invalid remote name {name!r}; use lowercase letters, numbers, "
            "hyphen, underscore"
        )
    return name


_JOIN_ADOPTION_STATE = threading.local()
_REGISTRATION_LOCK_STATE = threading.local()


def get_remote(name: str, *, budget_seconds: float = 15, adopt_joined: bool = True) -> dict | None:
    entry = _remote_block().get(name)
    if not isinstance(entry, dict):
        return entry
    # Keep the owning record name available to pre-staging admission without
    # changing the persisted secret-store schema.  The marker is internal and
    # never sent to a remote command or included in a public envelope.
    copy = dict(entry)
    if isinstance(name, str) and _NAME_RE.fullmatch(name):
        copy["_remote_name"] = name
    if adopt_joined and not getattr(_JOIN_ADOPTION_STATE, 'active', False):
        from sandbox.remote_runtime.join_adoption import needs_adoption, adopt_missing
        if needs_adoption(copy):
            _JOIN_ADOPTION_STATE.active = True
            try:
                return adopt_missing(name, copy, budget_seconds=budget_seconds)
            finally:
                _JOIN_ADOPTION_STATE.active = False
    return copy


def get_execution_remote(name: str, record: dict | None = None) -> dict | None:
    """Ordinary joined job selection observes actual installed CLI contracts."""
    record = get_remote(name) if record is None else record
    if not isinstance(record, dict) or record.get('joined') is not True:
        return record
    from sandbox.transports.remote_jobs import RemoteJobTransport
    from sandbox.remote_runtime.execution_capabilities import adopt_execution_capabilities
    transport = RemoteJobTransport(deploy=deploy_exact_working_tree, ssh_run=ssh_run,
        remote_lookup=lambda selected: record if selected == name else None,
        remote_sb_path=remote_sb_path)
    return adopt_execution_capabilities(name, record,
        lambda argv: transport.control(name, argv, timeout=15))


class RemoteRegistrationBusy(TimeoutError):
    """The registration lock stayed held past its wait budget.

    ``str()`` stays ``remote_registration_busy`` for existing callers;
    ``holder`` carries the secret-free record the holder wrote, when readable.
    """

    def __init__(self, holder: dict | None = None):
        super().__init__("remote_registration_busy")
        self.holder = holder


def _registration_lock_directory(*parts: str) -> Path:
    directory = Path(RUNTIME_DIR).expanduser().resolve() / "remote-registration"
    for part in (None, *parts):
        path = directory if part is None else directory / part
        if path.is_symlink():
            raise ValueError("remote registration lock directory is unsafe")
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        info = path.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or
                stat.S_IMODE(info.st_mode) & 0o077):
            raise ValueError("remote registration lock directory is unsafe")
        directory = path
    return directory


def _open_registration_lock(path: Path) -> int:
    if path.is_symlink():
        raise ValueError("remote registration lock file is unsafe")
    descriptor = os.open(
        path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    info = os.fstat(descriptor)
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or
            info.st_nlink != 1 or stat.S_IMODE(info.st_mode) & 0o077):
        os.close(descriptor)
        raise ValueError("remote registration lock file is unsafe")
    return descriptor


def _flock_until(descriptor: int, operation: int, deadline: float) -> bool:
    while True:
        try:
            fcntl.flock(descriptor, operation | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.02)


def _read_registration_holder(descriptor: int) -> dict | None:
    try:
        os.lseek(descriptor, 0, os.SEEK_SET)
        value = json.loads(os.read(descriptor, 4096).decode("utf-8") or "null")
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    if not isinstance(value, dict):
        return None
    holder = {key: value.get(key) for key in ("pid", "command", "remote", "started_at")}
    if not isinstance(holder["pid"], int):
        return None
    return holder


def _write_registration_holder(descriptor: int, name: str | None) -> None:
    argv = [os.path.basename(sys.argv[0] or "")] + list(sys.argv[1:3])
    record = {
        "pid": os.getpid(),
        "command": " ".join(part for part in argv if part)[:120],
        "remote": name,
        "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    try:
        os.ftruncate(descriptor, 0)
        os.lseek(descriptor, 0, os.SEEK_SET)
        os.write(descriptor, json.dumps(record, sort_keys=True).encode("utf-8"))
    except OSError:
        pass


def registration_lock_name(value) -> str | None:
    """The remote name to lock, or None when the caller has no valid name
    (the lock then covers the whole registry, as before spec 061)."""
    return value if isinstance(value, str) and _NAME_RE.fullmatch(value) else None


@contextmanager
def registered_remote_lock(name: str | None = None, *, timeout_seconds: float = 30):
    """Serialize supported remote registration writers and authority readers.

    With a remote name the lock covers that remote only (spec 061 FR-020): it
    takes a shared lock on ``registry.lock`` and an exclusive lock on
    ``remotes/<name>.lock``, so work holding one remote never delays another.
    Without a name it takes ``registry.lock`` exclusively and so excludes every
    named holder; only callers that cannot name the remote use that form.
    """
    if name is not None:
        name = validate_remote_name(name)
    held = getattr(_REGISTRATION_LOCK_STATE, 'held', None)
    if held is None or getattr(_REGISTRATION_LOCK_STATE, 'pid', None) != os.getpid():
        held = _REGISTRATION_LOCK_STATE.held = set()
        _REGISTRATION_LOCK_STATE.pid = os.getpid()
    if name in held or None in held:
        # Automatic CAS adoption can be reached under an existing authority
        # reader lock. The same thread already owns its OS lock descriptor.
        yield
        return
    if name is None and held:
        raise RemoteRegistrationBusy(None)  # Never upgrade a named/shared lock.
    directory = _registration_lock_directory()
    deadline = time.monotonic() + timeout_seconds
    registry = _open_registration_lock(directory / "registry.lock")
    acquired: list[int] = []
    try:
        if name is None:
            if not _flock_until(registry, fcntl.LOCK_EX, deadline):
                raise RemoteRegistrationBusy(_read_registration_holder(registry))
            acquired.append(registry)
            _write_registration_holder(registry, None)
            held.add(name)
            try:
                yield
            finally:
                held.remove(name)
            return
        if not _flock_until(registry, fcntl.LOCK_SH, deadline):
            raise RemoteRegistrationBusy(_read_registration_holder(registry))
        acquired.append(registry)
        own = _open_registration_lock(
            _registration_lock_directory("remotes") / f"{name}.lock")
        try:
            if not _flock_until(own, fcntl.LOCK_EX, deadline):
                raise RemoteRegistrationBusy(_read_registration_holder(own))
            acquired.append(own)
            _write_registration_holder(own, name)
            held.add(name)
            try:
                yield
            finally:
                held.remove(name)
        finally:
            os.close(own)
    finally:
        try:
            if acquired:
                fcntl.flock(registry, fcntl.LOCK_UN)
        finally:
            os.close(registry)


@contextmanager
def _registry_write_lock(timeout_seconds: float = 30):
    """Short exclusive lock around one read-modify-write of the remote block,
    so concurrent changes to different remotes cannot overwrite each other."""
    descriptor = _open_registration_lock(
        _registration_lock_directory() / "registry-write.lock")
    try:
        if not _flock_until(descriptor, fcntl.LOCK_EX,
                            time.monotonic() + timeout_seconds):
            raise RemoteRegistrationBusy(None)
        try:
            yield
        finally:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
    finally:
        os.close(descriptor)


def resolve_source_ref(project_root: str | Path, source_ref: str, *, require_clean: bool = True) -> str:
    """Resolve a named ref to one full commit before any remote mutation.

    Ordinary immutable deploys reject local dirty layers. Committed stack
    templates instead deliberately exclude those layers from publication.
    """
    root = Path(project_root).resolve()
    if type(require_clean) is not bool:
        raise ValueError('source ref cleanliness policy must be explicit')
    if not isinstance(source_ref, str) or not source_ref.strip() or "\x00" in source_ref:
        raise ValueError("source_ref is invalid")
    requested = source_ref.strip()
    resolved = subprocess.run(
        ["git", "rev-parse", "--verify", f"{requested}^{{commit}}"],
        cwd=str(root), env=git_environment(), capture_output=True, text=True, check=False,
    )
    commit = (resolved.stdout or "").strip().lower()
    if resolved.returncode != 0 or not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise ValueError("source_ref could not be resolved to a full commit")
    if require_clean:
        diff_text, untracked = capture_uncommitted(root)
        if diff_text.strip() or untracked:
            changed = changed_files_text(diff_text=diff_text, untracked=untracked)
            raise ValueError(
                "source_ref requires a clean working tree; immutable source was not combined "
                f"with local changes{changed}; leave out --source-ref to send "
                "the current files, or commit them"
            )
    return commit


def git_environment(*, overrides: dict[str, str] | None = None) -> dict[str, str]:
    """Return an environment isolated from a caller's repository selection.

    Hooks and tools commonly export ``GIT_DIR``, ``GIT_WORK_TREE`` and related
    repository-local variables.  Those values must never select the Sandbox
    checkout or a deployment source.  Transport settings are added only by
    the exact call that owns them.
    """
    environment = {
        key: value for key, value in os.environ.items()
        if not key.upper().startswith("GIT_")
    }
    if overrides:
        environment.update(overrides)
    return environment


def _local_head(root) -> str:
    result = subprocess.run(["git", "rev-parse", "--verify", "HEAD^{commit}"], cwd=str(root),
                            env=git_environment(), capture_output=True, text=True, check=False)
    if result.returncode != 0:
        current_branch(root, allow_detached=True)  # Says what is wrong with the checkout.
        raise RuntimeError("could not resolve the committed source tree")
    return result.stdout.strip()


def deploy_exact_working_tree(
    remote: dict,
    project_root: str | Path,
    *,
    source_ref: str | None = None,
    source_root: str | Path | None = None,
    required_subnets: int = 1,
    remote_name: str | None = None,
    push_timeout: int | None = None,
    committed_only: bool = False,
    diverged_fallback: bool = False,
    pinned_commit: str | None = None,
    owned_native: bool = False,
    start_ref: str | None = None,
) -> dict:
    """Deploy committed, modified, and untracked project state once.

    ``pinned_commit`` deploys that exact local commit object instead: it is
    pushed by SHA to its immutable ``sandbox-source-<sha>`` ref and no dirty
    working-tree overlay is applied, so a ``HEAD`` that moves (or a tree
    that goes dirty) while the deploy runs cannot change what is staged.

    ``diverged_fallback`` lets a caller that only needs the exact tree (a
    remote job) publish to the immutable ``sandbox-source-<sha>`` ref when the
    managed remote branch has diverged, instead of refusing. ``sb deploy``
    keeps the strict default: it never moves or forks a named branch.

    ``start_ref`` pushes the commit to that ref and stops there: the shared
    checkout is not touched, and the result carries the one captured overlay
    for ``sandbox.workspaces.staged_source``. Its content is measured there.

    This is the reusable deploy primitive for remote jobs.  It intentionally
    returns identity metadata rather than a mutable instance record, allowing a
    job to prove which exact working tree it was accepted against.

    The storage floor, the deploy repo and every later step share one
    ``$SANDBOX_HOME`` lookup: the whole deploy runs inside
    ``remote_home_cache()`` (a caller's open cache is reused).
    """
    with remote_home_cache():
        return _deploy_exact_working_tree(
            remote, project_root, source_ref=source_ref, source_root=source_root,
            required_subnets=required_subnets, remote_name=remote_name,
            push_timeout=push_timeout, committed_only=committed_only,
            diverged_fallback=diverged_fallback, pinned_commit=pinned_commit,
            owned_native=owned_native, start_ref=start_ref)


def _deploy_exact_working_tree(remote, project_root, *, source_ref, source_root,
                               required_subnets, remote_name, push_timeout,
                               committed_only, diverged_fallback, pinned_commit,
                               owned_native, start_ref=None) -> dict:
    root = Path(project_root).resolve()
    if type(committed_only) is not bool or (committed_only and source_ref is None):
        raise ValueError('committed-only publication requires an explicit source ref')
    if pinned_commit is not None and source_ref is not None:
        raise ValueError('a pinned commit and a source ref cannot be combined')
    push_timeout = normalize_remote_push_timeout(
        REMOTE_PUSH_TIMEOUT_DEFAULT_SECONDS if push_timeout is None else push_timeout
    )
    # A missing source cannot be inspected by the local Git capture pass.  Run
    # the bounded capacity gate first in that case so a blocked deploy returns
    # its admission decision instead of leaking a local cwd error.  Existing
    # source trees still pass the public dirty-overlay size/byte limits before
    # the remote probe; those limits are part of the deploy envelope contract.
    effective_subnets = 0 if owned_native else required_subnets
    network_capacity = None
    if not root.is_dir():
        admitted_remote_name = remote_name
        if not (isinstance(admitted_remote_name, str)
                and re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", admitted_remote_name)):
            candidate = remote.get("_remote_name") if isinstance(remote, dict) else None
            admitted_remote_name = candidate if isinstance(candidate, str) \
                and re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", candidate) else None
        network_capacity = remote_network_capacity_admission(
            remote, required_subnets=effective_subnets, remote_name=admitted_remote_name,
        )
        if network_capacity.get("ok") is not True:
            raise NetworkCapacityAdmissionError(network_capacity)
    resolved_source = (resolve_source_ref(root, source_ref,
        **({'require_clean': False} if committed_only else {})) if source_ref is not None else None)
    for _attempt in range(3):
        head = _local_head(root) if start_ref and pinned_commit is None else pinned_commit
        diff_text, untracked = (capture_uncommitted(root)
                                if resolved_source is None and pinned_commit is None else ("", []))
        overlay = snapshot_dirty_overlay(root, diff_text, untracked)
        if head == pinned_commit or head == _local_head(root):
            break
    else:
        raise RuntimeError("the checkout's commit kept changing while its files were read; start again")
    # A detached HEAD (the normal PR-review checkout) is pushed to an
    # immutable sandbox-source-<sha> ref; only a named branch is pushed by name.
    # Resolved here, before the first remote operation, so a project without a
    # commit is refused without touching the remote.
    branch = (current_branch(root, allow_detached=True)
              if resolved_source is None and pinned_commit is None else None)
    # Source and artifact limits are validated locally before admission. The
    # capacity probe remains the first remote operation and must precede
    # ensure_deploy_repo(), push, reset, upload, and workspace staging.
    admitted_remote_name = remote_name
    if not (isinstance(admitted_remote_name, str)
            and re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", admitted_remote_name)):
        candidate = remote.get("_remote_name") if isinstance(remote, dict) else None
        admitted_remote_name = candidate if isinstance(candidate, str) \
            and re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", candidate) else None
    if network_capacity is None:
        network_capacity = remote_network_capacity_admission(
            remote, required_subnets=effective_subnets, remote_name=admitted_remote_name,
        )
        if network_capacity.get("ok") is not True:
            raise NetworkCapacityAdmissionError(network_capacity)
    # Spec 066: the storage floor is the second admission, still before any
    # remote write. It is a no-op unless the remote declares a floor.
    storage_floor = None
    if isinstance(remote, dict) and remote.get("storage_floor_gb") is not None:
        from sandbox.resources.storage_floor import (
            StorageFloorAdmissionError, remote_storage_floor_admission,
        )
        floor_kwargs = {"owned_native": True} if owned_native else {}
        storage_floor = remote_storage_floor_admission(
            remote, deploy_target_path(remote, root, home_timeout=push_timeout), **floor_kwargs)
        if storage_floor is not None and storage_floor.get("ok") is not True:
            raise StorageFloorAdmissionError(storage_floor)
    target = ensure_deploy_repo(remote, root, home_timeout=push_timeout)
    # Only a caller that accepts the exact tree instead of the named branch (a
    # remote job, ``diverged_fallback``) may publish to the SHA ref when the
    # branch stays locked; everyone else keeps the named-branch push.
    if start_ref:
        push_commits(remote, root, target, None, push_timeout=push_timeout,
                     pinned_commit=head, destination=start_ref)
        identity = hashlib.sha256(f"{head}:{overlay['digest']}:{target}".encode()).hexdigest()
        return {"target_path": target, "commit": head, "dirty": bool(diff_text or untracked),
                "dirty_digest": overlay["digest"], "identity": f"sha256:{identity}",
                "network_capacity": network_capacity, "storage_floor": storage_floor,
                "resolved_commit": head, "start_ref": start_ref, "overlay": overlay}
    push_options = dict(source_ref=source_ref, resolved_sha=resolved_source,
                        source_root=source_root, push_timeout=push_timeout,
                        allow_detached=True, fallback_to_sha_ref=diverged_fallback is True,
                        pinned_commit=pinned_commit)
    try:
        pushed_sha = push_commits(remote, root, target, branch, **push_options)
    except RemoteBranchDiverged:
        # A rewritten local history (rebase, amend) cannot fast-forward the
        # remote branch, and deploy never force-pushes. A remote job needs the
        # exact tree, not the branch, so it takes the immutable ref a detached
        # checkout would use. The named branch on the remote is left as it was.
        if diverged_fallback is not True or branch is None:
            raise
        pushed_sha = push_commits(remote, root, target, None, **push_options)
    content_receipt = {}
    applied = update_target_to(
        remote, target, pushed_sha,
        project_root=root if resolved_source is None and pinned_commit is None else None,
        diff_text=diff_text, untracked=untracked, overlay_snapshot=overlay,
        content_receipt=content_receipt,
    )
    dirty = overlay["digest"]
    identity = hashlib.sha256(f"{pushed_sha}:{dirty}:{target}".encode()).hexdigest()
    return {"target_path": target, "commit": pushed_sha, "dirty": bool(diff_text or untracked),
            "content_digest": content_receipt['content_digest'],
            "dirty_digest": dirty, "identity": f"sha256:{identity}",
            "uncommitted_files_applied": applied,
            "network_capacity": network_capacity,
            "storage_floor": storage_floor,
            "source_ref": source_ref,
            # For a nested immutable deploy the pushed commit is the
            # source-root subtree artifact; retain the user's resolved ref as
            # the provenance identity rather than replacing it with the
            # synthetic tree SHA.
            "resolved_commit": resolved_source or pushed_sha,
            "source_immutable": resolved_source is not None}


def register_workspace_deployment_receipt(
    remote: dict, deployed: dict, project_identity: str,
) -> str:
    """Persist an opaque remote-side receipt for one exact deployed tree.

    Workspace control receives only the receipt ID.  The protected target path
    stays inside the deployment adapter and the remote controller's owner-only
    receipt store; it is never serialized as a workspace CLI argument.
    """
    import base64
    import shlex

    target = deployed.get("target_path")
    commit = deployed.get("commit")
    source_identity = deployed.get("identity")
    if not all(isinstance(item, str) and item for item in (
            target, commit, source_identity, project_identity)):
        raise RuntimeError("exact deployment did not produce a registerable receipt")
    receipt_id = "wdr_" + hashlib.sha256(
        f"{project_identity}\0{source_identity}\0{target}".encode()
    ).hexdigest()
    payload = json.dumps({
        "schema_version": 1,
        "receipt_id": receipt_id,
        "project_identity": project_identity,
        "checkout_locator": target,
        "source_checkout_locator": deployed.get("source_checkout_locator"),
        "source_identity": source_identity,
        "commit": commit,
        "dirty_digest": deployed.get("dirty_digest"),
    }, sort_keys=True, separators=(",", ":")).encode()
    encoded = base64.b64encode(payload).decode("ascii")
    receipt_root = resolve_sandbox_home(remote) + "/runtime/workspaces/deployment-receipts"
    program = (
        "import base64,os,pathlib,sys,tempfile;"
        "root=pathlib.Path(sys.argv[1]);rid=sys.argv[2];data=base64.b64decode(sys.argv[3]);"
        "root.mkdir(parents=True,exist_ok=True,mode=0o700);os.chmod(root,0o700);"
        "fd,tmp=tempfile.mkstemp(prefix='.'+rid+'.',dir=root);os.fchmod(fd,0o600);"
        "f=os.fdopen(fd,'wb');f.write(data);f.flush();os.fsync(f.fileno());f.close();"
        "os.replace(tmp,root/(rid+'.json'))"
    )
    command = shlex.join(["python3", "-c", program, receipt_root, receipt_id, encoded])
    result = ssh_run(remote, command, timeout=30)
    if result.returncode != 0:
        raise RuntimeError("could not persist exact deployment receipt")
    return receipt_id


_ANY_REMOTE = object()


def put_remote(name: str, _lock_timeout: float = 30, *, _expected=_ANY_REMOTE,
               _remove=(), **fields) -> dict:
    """Insert or update one remote's entry. Idempotent by design -- re-adding
    an existing name updates it rather than erroring (spec FR-005's
    idempotency expectation, applied to registration too). A ``None`` field
    is ignored; ``_remove`` names the fields to delete."""
    deadline = time.monotonic() + _lock_timeout
    with registered_remote_lock(registration_lock_name(name),
                                timeout_seconds=_lock_timeout), \
            _registry_write_lock(timeout_seconds=max(0, deadline - time.monotonic())):
        block = _remote_block()
        if _expected is not _ANY_REMOTE:
            expected = ({k: v for k, v in _expected.items() if k != "_remote_name"}
                        if isinstance(_expected, dict) else _expected)
            if block.get(name) != expected:
                raise RuntimeError("remote_registration_changed")
        entry = dict(block.get(name) or {})
        entry.update({k: v for k, v in fields.items() if v is not None})
        for key in _remove:
            entry.pop(key, None)
        block[name] = entry
        _write_remote_block(block)
        return entry


def remove_remote(name: str) -> bool:
    """Forget a remote locally. NEVER touches the VPS itself (spec FR-003) --
    any instance already running there is unaffected by this call."""
    with registered_remote_lock(registration_lock_name(name)), _registry_write_lock():
        block = _remote_block()
        existed = block.pop(name, None) is not None
        if existed:
            _write_remote_block(block)
        return existed


def list_remotes() -> dict:
    return _remote_block()


def control_auth_headers(remote: dict) -> dict | None:
    """Authorization for a remote's control service, or None when this registration has none.

    A registration made with `sb remote join` has no token: the control
    service admits it as a node of its tailnet once the owner allows that.
    """
    if (remote.get('joined') is True and remote.get('control_access') == 'tailnet'
            and remote.get('control_transport') == 'tailscale'):
        return {}
    token = remote.get("bearer_token")
    if isinstance(token, str) and token:
        return {"Authorization": f"Bearer {token}"}
    if remote.get("control_access") == "tailnet" and remote.get("control_transport") == "tailscale":
        return {}
    return None


def control_ready(remote: dict) -> bool:
    return bool(remote.get("control_url")) and control_auth_headers(remote) is not None


def mint_bearer_token() -> str:
    """A fresh, cryptographically random token -- never user-supplied, never
    echoed back once stored (CLAUDE.md secrets rule)."""
    return secrets.token_hex(32)


_SSH_CONNECTION_RE = re.compile(
    r"(?:ssh://)?[^\s/@:]+@(?:\[[^\]\s]+\]|[^\s/:]+)(?::\d+)?"
)


def redact_ssh_connection(value: str, remote: dict | None = None) -> str:
    """Remove remote identities and paths without network lookups."""
    # Mask credentials first: a username such as "token" must not erase the
    # assignment prefix before the credential redactor sees it.
    text = redact_text(str(value or ""))
    if remote and remote.get("ssh"):
        ssh = str(remote["ssh"])
        try:
            parts = parse_ssh_target(ssh)
        except ValueError:
            return "[redacted SSH diagnostic]"
        host, port = parts["host"], parts["port"]
        user = parts["target"].rsplit("@", 1)[0] if "@" in parts["target"] else ""
        # OpenSSH may report a resolved IP instead of the registered hostname.
        text = re.sub(r"(?i)connect to host \S+ port \d+",
                      "connect to [redacted SSH target]", text)
        text = re.sub(r"(?i)Permanently added (['\"])[^'\"]+\1",
                      "Permanently added '[redacted SSH target]'", text)
        identities = {ssh, f"ssh://{ssh}", host, f"[{host}]", user}
        if port is not None:
            identities.update({f"{host}:{port}", f"[{host}]:{port}"})
            text = re.sub(rf"(?i)\bport\s+{port}\b", "port [redacted SSH port]", text)
        for identity in sorted(filter(None, identities), key=len, reverse=True):
            text = re.sub(r"(?<![A-Za-z0-9_.-])" + re.escape(identity)
                          + r"(?![A-Za-z0-9_.-])", "[redacted SSH target]", text)
    if remote:
        # Paths in remote stderr need no resolution: hide the absolute path,
        # including non-default Sandbox homes, and retain the error description.
        text = re.sub(r"(['\"])/[^'\"\r\n]*\1", r"\1[redacted remote path]\1", text)
        text = re.sub(r"(?<![\w:/])/[^\s'\"<>]+", "[redacted remote path]", text)
    return _SSH_CONNECTION_RE.sub("[redacted SSH target]", text)


def _safe_remote_diagnostic(result, remote: dict | None = None, *, limit: int = 1000) -> str:
    """Bound stderr before decoding; redact before the final display limit."""
    value = getattr(result, "stderr", "") or ""
    if not isinstance(value, (str, bytes)):
        return ""
    if len(value) > 16 * 1024:
        value = value[-16 * 1024:]
        # Drop a cut first line: its credential prefix may lie outside the tail.
        newline = b"\n" if isinstance(value, bytes) else "\n"
        value = value.partition(newline)[2]
    if isinstance(value, bytes):
        value = value.decode("utf-8", errors="replace")
    return redact_ssh_connection(value.strip(), remote)[-limit:]


def parse_ssh_target(ssh_value: str) -> dict:
    """Normalize ssh://user@host[:port] or user@host[:port] into command parts."""
    raw = (ssh_value or "").strip()
    if not raw:
        raise ValueError("remote has no ssh connection string configured")
    if raw.startswith("ssh://"):
        parsed = urlsplit(raw)
        if not parsed.hostname:
            raise ValueError("invalid SSH connection string")
        user = parsed.username or ""
        host = parsed.hostname
        port = parsed.port
    else:
        user = ""
        hostport = raw
        if "@" in hostport:
            user, hostport = hostport.rsplit("@", 1)
        port = None
        if hostport.startswith("[") and "]" in hostport:
            host = hostport[1:hostport.index("]")]
            rest = hostport[hostport.index("]") + 1:]
            if rest.startswith(":") and rest[1:].isdigit():
                port = int(rest[1:])
        elif ":" in hostport and hostport.rsplit(":", 1)[1].isdigit():
            host, port_s = hostport.rsplit(":", 1)
            port = int(port_s)
        else:
            host = hostport
    if not host:
        raise ValueError("invalid SSH connection string")
    display_host = f"[{host}]" if ":" in host and not host.startswith("[") else host
    target = f"{user}@{display_host}" if user else display_host
    return {"target": target, "host": host, "port": port}


def remote_ssh_parts(remote_or_target) -> dict:
    ssh_value = (
        remote_or_target.get("ssh")
        if isinstance(remote_or_target, dict)
        else remote_or_target
    )
    return parse_ssh_target(ssh_value or "")


def _ssh_control_dir() -> Path:
    """Short, per-user directory for OpenSSH multiplexing sockets."""
    return Path(RUNTIME_DIR) / "s"


def _ensure_ssh_control_dir() -> Path:
    """Create the local socket directory before handing it to OpenSSH."""
    directory = _ssh_control_dir()
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    directory.chmod(0o700)
    return directory


# A session without a shared master has no other liveness check. After a
# laptop sleep or a network path change, ssh would otherwise wait on a dead
# connection until the caller's own timeout. These probes are SSH protocol
# messages answered by the server's sshd, so a remote command may stay silent
# for any length of time; only an unanswered link ends the session (~30 s).
_UNSHARED_KEEPALIVE = ("-o", "ServerAliveInterval=10", "-o", "ServerAliveCountMax=3")


def _ssh_connection_options(multiplex: bool = True) -> list[str]:
    options = [
        "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=10",
        "-o", "ConnectionAttempts=1",
    ]
    if not multiplex:
        options.extend(_UNSHARED_KEEPALIVE)
    else:
        control_path = _ssh_control_dir() / "cm-%C"
        # %C expands to40hex; OpenSSH binds a temporary master path with a
        # dot+16-character suffix before publishing the socket. Count bytes
        # and the terminating NUL before launching ANY remote command.
        limit = 108 if sys.platform.startswith('linux') else 104
        expanded = str(control_path).replace('%C', '0' * 40)
        if len(os.fsencode(expanded)) + 17 + 1 > limit:
            options.extend(['-o', 'ControlMaster=no', '-o', 'ControlPath=none', *_UNSHARED_KEEPALIVE])
        else:
            options.extend([
                "-o", "ControlMaster=auto",
                "-o", f"ControlPersist={_CONTROL_PERSIST_SECONDS}",
                "-o", f"ControlPath={control_path}",
                "-o", "ServerAliveInterval=30",
                "-o", "ServerAliveCountMax=3",
            ])
    return options


def _ssh_transport_parts(remote_or_target):
    parts = remote_ssh_parts(remote_or_target)
    # Tailnet HTTP control on an existing owner registration does not imply
    # that its separately provisioned SSH server supports Tailscale SSH.
    tailnet = isinstance(remote_or_target, dict) and remote_or_target.get('joined') is True
    if not tailnet:
        return parts, False
    if remote_or_target.get('control_transport') != 'tailscale':
        raise ValueError('tailnet_ssh_target_unavailable: joined transport cannot fall back to ordinary SSH')
    address = remote_or_target.get('tailscale_host')
    if not isinstance(address, str):
        raise ValueError('tailnet_ssh_target_unavailable: a verified Tailnet address is required')
    try:
        parsed = ipaddress.ip_address(address)
    except ValueError:
        raise ValueError('tailnet_ssh_target_unavailable: a verified Tailnet address is required') from None
    networks = (ipaddress.ip_network('100.64.0.0/10'), ipaddress.ip_network('fd7a:115c:a1e0::/48'))
    if not any(parsed.version == network.version and parsed in network for network in networks):
        raise ValueError('tailnet_ssh_target_unavailable: public SSH fallback is disabled')
    user = parts['target'].rpartition('@')[0]
    if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_.-]*[$]?', user) or parts['port'] not in (None, 22):
        raise ValueError('tailnet_ssh_target_unavailable: Tailscale SSH requires the selected Linux user on port22')
    host = str(parsed)
    target = user + '@' + (f'[{host}]' if parsed.version == 6 else host)
    return {'target': target, 'host': host, 'port': None}, True


def _ssh_transport_options(tailnet, multiplex, control=None):
    options = _ssh_connection_options(False if tailnet else multiplex)
    if tailnet:
        # OpenSSH to a Tailnet address reaches the Tailscale SSH server. Ignore
        # client config/keys and never reuse a login of another invocation, which
        # may be older than a local Tailnet switch. ``control`` is this
        # process's own connection (_ssh_connection); without it the command
        # connects alone.
        options = ['-F', '/dev/null', *options,
            '-o', 'IdentityAgent=none', '-o', 'IdentitiesOnly=yes', '-o', 'PubkeyAuthentication=no',
            '-o', 'PasswordAuthentication=no', '-o', 'KbdInteractiveAuthentication=no',
            '-o', 'PreferredAuthentications=none',
            *(control.options() if control is not None else
              ('-o', 'ProxyCommand=none', '-o', 'ControlMaster=no', '-o', 'ControlPath=none')),
            '-o', 'ProxyJump=none']
    return options


@contextmanager
def _ssh_session(remote_or_target, *, may_open=True, deadline: float | None = None):
    """The connection arguments of one short command, for the builders below.

    Long streams do not come here: they pass ``multiplex=False`` and connect
    alone, so a lost shared connection never ends them.
    """
    try:
        _ensure_ssh_control_dir()
    except OSError:
        yield {'multiplex': False}
        return
    if not (isinstance(remote_or_target, dict) and remote_or_target.get('joined') is True):
        yield {'multiplex': True}
        return
    target = _ssh_transport_parts(remote_or_target)[0]['target']
    with _ssh_connection.lease(_ssh_control_dir(), target, may_open=may_open, deadline=deadline) as control:
        yield {'multiplex': True, **({} if control is None else {'control': control})}


def remote_ssh_transport_parts(remote_or_target) -> dict:
    """Resolved SSH endpoint for operands paired with the shared transport."""
    return _ssh_transport_parts(remote_or_target)[0]


def ssh_command_args(remote_or_target, command: str, *, multiplex: bool = True,
                     control=None) -> list[str]:
    parts, tailnet = _ssh_transport_parts(remote_or_target)
    args = ["ssh", *_ssh_transport_options(tailnet, multiplex, control)]
    if parts["port"]:
        args.extend(["-p", str(parts["port"])])
    args.extend([parts["target"], command])
    return args


def scp_command_args(remote_or_target, local_path: str, remote_path: str,
                     *, multiplex: bool = True, control=None) -> list[str]:
    parts, tailnet = _ssh_transport_parts(remote_or_target)
    args = ["scp", *_ssh_transport_options(tailnet, multiplex, control)]
    if parts["port"]:
        args.extend(["-P", str(parts["port"])])
    args.extend([local_path, f"{parts['target']}:{remote_path}"])
    return args


def git_ssh_command(remote_or_target, *, multiplex: bool = True, control=None) -> str:
    """Shell-safe SSH command for Git's direct VPS transport."""
    parts, tailnet = _ssh_transport_parts(remote_or_target)
    args = ["ssh", *_ssh_transport_options(tailnet, multiplex, control)]
    if tailnet:
        args.extend(['-o', 'HostName=' + parts['host']])
    if parts["port"]:
        args.extend(["-p", str(parts["port"])])
    return shlex.join(args)


def git_ssh_url(remote: dict, path: str) -> str:
    parts, _tailnet = _ssh_transport_parts(remote)
    push_path = path if path.startswith("/") else f"/{path}"
    if parts["port"]:
        return f"ssh://{parts['target']}:{parts['port']}{push_path}"
    return f"ssh://{parts['target']}{push_path}"


def ssh_host(ssh_value: str) -> str:
    return remote_ssh_parts(ssh_value)["host"]


def ssh_run(remote: dict, command: str, timeout: float = 30,
            input_data=None, *, deadline: float | None = None) -> subprocess.CompletedProcess:
    """Run `command` on the remote over SSH. Shells to the system `ssh` binary
    using the remote's stored connection string -- no new pip dependency, same
    pattern as shelling to `docker`/`wp` elsewhere in this codebase. check=False:
    callers interpret returncode/stdout/stderr themselves, never a bare
    exception on a nonzero remote exit."""
    budget = {} if deadline is None else {"deadline": deadline}
    return ssh_process(remote, command, input_data=input_data, timeout=timeout, **budget)


def _owner_host_target(target):
    # The module name is only an import filter, never authority. The sibling
    # adapter's exact issued type and current retained process proof are required.
    if type(target).__module__ != 'sandbox.hosting.server_cli_target':
        return None
    from sandbox.hosting.server_cli_target import OwnerHostTarget, require_owner_target
    if type(target) is not OwnerHostTarget:
        raise ValueError('an exact current owner host target is required')
    require_owner_target(target)
    return target


def ssh_run_bounded(remote_or_target, command: str, *, timeout: int = 30,
                    max_output: int = 65_536,
                    terminate_on_output_limit: bool = True):
    """Run SSH with concurrent, separately capped stdout and stderr drains.

    Stateful callers use the returned ``termination_reason`` to distinguish a
    normal child exit from local timeout or output-limit termination. The
    command is never replayed here because either termination leaves remote
    completion unknown.
    """
    from sandbox.services.process import BoundedProcessRunner
    owner = _owner_host_target(remote_or_target)
    if owner is not None:
        if not callable(getattr(owner, 'process_bounded', None)):
            raise RuntimeError('owner local bounded-output process adapter is unavailable')
        return owner.process_bounded(command, timeout=timeout, max_output=max_output,
                                     terminate_on_output_limit=terminate_on_output_limit)

    with _ssh_session(remote_or_target) as session:
        return BoundedProcessRunner(
            max_output=max_output,
            terminate_on_output_limit=terminate_on_output_limit,
        ).run(tuple(ssh_command_args(remote_or_target, command, **session)), timeout=timeout)


def ssh_stream(remote_or_target, command: str, *, timeout: int = 30,
               on_line=None, input_data: bytes | None = None) -> subprocess.CompletedProcess:
    """Run one SSH command while forwarding complete output lines.

    The regular ``ssh_process`` API deliberately buffers output for callers
    that need a bounded result.  Long-lived hosting builds need a different
    contract: emit lines as they arrive, retain only a bounded tail for error
    reporting, and raise a timeout with that tail attached.  This helper keeps
    the same SSH argument and multiplexing policy as ``ssh_process`` and never
    retries an ambiguous command. ``input_data`` goes to the command's stdin,
    which is then closed; a server owner does not take it here.
    """
    owner = _owner_host_target(remote_or_target)
    if owner is not None:
        if input_data is not None:
            raise ValueError("a streamed owner command cannot take input")
        return owner.stream(command, timeout=timeout, on_line=on_line)
    # Long builds get their own connection. A shared ControlMaster is reused
    # by every concurrent `sb` call to the host, and when it drops, each
    # session riding it exits 255 even if the remote command finished.
    args = ssh_command_args(remote_or_target, command, multiplex=False)
    unsent = memoryview(input_data or b"")
    tail = bytearray()
    pending = bytearray()
    tail_limit = 128 * 1024
    started = time.monotonic()

    def retain(value: bytes) -> None:
        tail.extend(value)
        if len(tail) > tail_limit:
            del tail[:-tail_limit]

    def emit(value: bytes) -> None:
        if on_line is None:
            return
        try:
            on_line(value.decode("utf-8", errors="replace").rstrip("\r"))
        except Exception:
            # Progress observers must never change the remote command result.
            return

    def drain(value: bytes) -> None:
        if not value:
            return
        pending.extend(value)
        while b"\n" in pending:
            line, _, rest = pending.partition(b"\n")
            pending[:] = rest
            line_with_newline = line + b"\n"
            retain(line_with_newline)
            emit(line)

    proc = subprocess.Popen(
        args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL if input_data is None else subprocess.PIPE, bufsize=0,
    )
    selector = None
    try:
        selector = selectors.DefaultSelector()
        selector.register(proc.stdout, selectors.EVENT_READ)
        if input_data is not None:
            # Never block on the write: the deadline and the output need the same loop.
            os.set_blocking(proc.stdin.fileno(), False)
            selector.register(proc.stdin, selectors.EVENT_WRITE)
        while True:
            remaining = timeout - (time.monotonic() - started)
            if remaining <= 0:
                proc.kill()
                try:
                    residual = proc.stdout.read() or b""
                except (OSError, ValueError):
                    residual = b""
                drain(residual)
                if pending:
                    retain(bytes(pending))
                    emit(bytes(pending))
                    pending.clear()
                proc.wait(timeout=1)
                error = subprocess.TimeoutExpired(
                    args, timeout,
                    output=bytes(tail).decode("utf-8", errors="replace"),
                )
                error.stdout = bytes(tail).decode("utf-8", errors="replace")
                error.stderr = ""
                raise error
            ready = {key.fileobj for key, _ in selector.select(min(remaining, 0.25))}
            if input_data is not None and proc.stdin in ready:
                try:
                    unsent = unsent[os.write(proc.stdin.fileno(), unsent[:64 * 1024]):]
                except BlockingIOError:
                    pass
                except OSError:
                    unsent = unsent[:0]  # The command ended early; its exit code says why.
                if not unsent:
                    selector.unregister(proc.stdin)
                    proc.stdin.close()
            if proc.stdout in ready:
                try:
                    chunk = os.read(proc.stdout.fileno(), 64 * 1024)
                except (OSError, ValueError):
                    chunk = b""
                if chunk:
                    drain(chunk)
                    continue
                selector.unregister(proc.stdout)
                if input_data is not None and not proc.stdin.closed:
                    # The command may wait for the end of its input before it exits.
                    selector.unregister(proc.stdin)
                    proc.stdin.close()
                break
            if proc.poll() is not None:
                # Give the pipe one final read after the child exits.
                continue
        if pending:
            retain(bytes(pending))
            emit(bytes(pending))
            pending.clear()
        returncode = proc.wait(timeout=1)
    except BaseException:
        if proc.poll() is None:  # Never leave ssh running without a reader.
            proc.kill()
            proc.wait()
        raise
    finally:
        if selector is not None:
            selector.close()
        for pipe in (proc.stdin, proc.stdout):
            try:
                pipe.close()
            except (OSError, ValueError, AttributeError):
                pass
    return subprocess.CompletedProcess(
        args, returncode,
        stdout=bytes(tail).decode("utf-8", errors="replace"), stderr="",
    )


def ssh_run_batch(remote: dict, commands: list[str], timeout: int = 30) -> subprocess.CompletedProcess:
    """Run several independent shell commands in one SSH session.

    This is for orchestration steps that do not need individual interactive
    output. Each command remains a separate line under ``set -e``; callers get
    one combined exit status and avoid one SSH channel/process per item.
    """
    if not commands:
        return subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")
    script = "set -e\n" + "\n".join(commands) + "\n"
    return ssh_process(remote, "sh -s", input_data=script, timeout=timeout)


def ssh_process(remote_or_target, command: str, *, input_data=None,
                timeout: float = 30, deadline: float | None = None) -> subprocess.CompletedProcess:
    """Run one SSH session through the shared multiplexing policy.

    ``input_data`` supports streamed tar/script uploads without bypassing the
    control socket. It is intentionally a single command/session API; callers
    still get an isolated remote shell and normal SSH exit status. The timeout
    includes setup of the shared SSH connection.
    """
    owner = _owner_host_target(remote_or_target)
    if owner is not None:
        return owner.process(command, timeout=timeout, input_data=input_data)
    is_text = input_data is None or isinstance(input_data, str)
    # A timeout is ambiguous: the remote command may still be running after the
    # local SSH client is terminated. Never replay it automatically, because a
    # second launch can race a stateful operation such as `sb ensure`.
    # With no input, the child must not read the caller's stdin: ssh would swallow
    # the rest of a `while read` loop around this command.
    stdin = {} if input_data is not None else {"stdin": subprocess.DEVNULL}
    end = time.monotonic() + timeout
    end = end if deadline is None else min(end, deadline)
    if end <= time.monotonic():
        raise subprocess.TimeoutExpired("ssh", timeout)
    with _ssh_session(remote_or_target, deadline=end) as session:
        args = ssh_command_args(remote_or_target, command, **session)
        remaining = end - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired("ssh", timeout)
        # A command may print bytes that are not UTF-8 (a log, a binary): keep the
        # rest of its output instead of losing all of it to a decoding error.
        return subprocess.run(
            args,
            input=input_data, capture_output=True, text=is_text,
            errors="replace" if is_text else None,
            timeout=remaining, check=False, **stdin,
        )


def scp_run(remote: dict, local_path: str, remote_path: str,
            timeout: int = 60) -> subprocess.CompletedProcess:
    """Copy one file over SCP, bypassing mux only if local setup fails."""
    # scp puts ControlMaster=no first, so it can use a connection but not open one.
    with _ssh_session(remote, may_open=False) as session:
        return subprocess.run(
            scp_command_args(remote, local_path, remote_path, **session),
            capture_output=True, text=True, timeout=timeout, check=False,
        )


def classify_ssh_failure(text: str) -> str:
    """Name an SSH client failure from its message."""
    diagnostic = text.lower()
    if "permission denied" in diagnostic or "authentication" in diagnostic:
        return "authentication_failed"
    if "could not resolve" in diagnostic or "name or service not known" in diagnostic:
        return "dns_failed"
    if "connection refused" in diagnostic:
        return "connection_refused"
    if "no route" in diagnostic or "network is unreachable" in diagnostic:
        return "network_unreachable"
    return "unreachable"


def check_reachable_diagnostic(remote: dict) -> dict[str, object]:
    """Run one strict, read-only SSH liveness probe with safe diagnostics.

    Reachability is intentionally independent from the normal multiplexed
    transport.  A stale or broken ControlMaster must not turn a healthy host
    into a false negative (or make the probe create a socket as a side effect),
    so this path invokes exactly one ``ssh ... true`` with multiplexing disabled
    and a bounded client/connect timeout. It never falls back to ``ssh_run``.
    Only a stable state and measured latency are returned; SSH output and
    targets never cross this boundary.
    """
    started = time.monotonic()
    try:
        parts, tailnet = _ssh_transport_parts(remote)
    except (OSError, TypeError, ValueError):
        return {"reachable": False, "state": "invalid_target", "latency_ms": None}
    args = [
        "ssh",
        "-o", "BatchMode=yes",
        "-o", f"ConnectTimeout={REMOTE_REACHABILITY_CONNECT_TIMEOUT_SECONDS}",
        "-o", "ConnectionAttempts=1",
        "-o", "ControlMaster=no",
    ]
    if parts["port"]:
        args.extend(["-p", str(parts["port"])])
    args.extend([parts["target"], "true"])
    if tailnet:
        args = ssh_command_args(remote, 'true', multiplex=False)
        args = [f'ConnectTimeout={REMOTE_REACHABILITY_CONNECT_TIMEOUT_SECONDS}'
                if arg == 'ConnectTimeout=10' else arg for arg in args]
    try:
        res = subprocess.run(
            args, capture_output=True, text=True,
            timeout=REMOTE_REACHABILITY_TIMEOUT_SECONDS, check=False,
        )
    except subprocess.TimeoutExpired:
        return {
            "reachable": False,
            "state": "timeout",
            "latency_ms": REMOTE_REACHABILITY_TIMEOUT_SECONDS * 1000,
        }
    except (subprocess.SubprocessError, OSError):
        return {
            "reachable": False,
            "state": "probe_unavailable",
            "latency_ms": round((time.monotonic() - started) * 1000),
        }
    latency_ms = round((time.monotonic() - started) * 1000)
    if res.returncode == 0:
        state = "reachable"
    else:
        state = classify_ssh_failure(f"{res.stderr or ''} {res.stdout or ''}")
    return {"reachable": state == "reachable", "state": state, "latency_ms": latency_ms}


def check_reachable(remote: dict) -> bool:
    """Return only the boolean compatibility view of the liveness probe."""
    return bool(check_reachable_diagnostic(remote).get("reachable"))


def remote_doctor_checks(remote: dict) -> list[dict]:
    """Return bounded, secret-safe readiness facts for one remote target.

    This is read-only: it checks recorded transport state, SSH reachability,
    and the authenticated streamable-HTTP route without exposing a connection
    string or bearer token. ``doctor`` owns presentation; this module owns the
    remote-specific probe policy.
    """
    checks: list[dict] = []
    # Spec 061 FR-017: remedies name the remote when the record carries it.
    label = remote.get("_remote_name") if isinstance(remote.get("_remote_name"), str) \
        and _NAME_RE.fullmatch(remote.get("_remote_name")) else "<name>"
    ssh_configured = bool(remote.get("ssh"))
    checks.append({"label": "SSH configured", "ok": ssh_configured,
                   "hint": "register it with `./sb remote add <name> <ssh-url>`"})
    if not ssh_configured:
        return checks
    provisioned = bool(remote.get("provisioned"))
    checks.append({"label": "provisioned", "ok": provisioned,
                   "hint": "run `./sb remote provision <name> --control-host <hostname>`"})
    if not provisioned:
        return checks

    transport = remote.get("control_transport")
    control_url = remote.get("control_url")
    token = remote.get("bearer_token")
    authorized = control_auth_headers(remote) is not None
    transport_ok = transport in {"https", "tailscale"}
    checks.extend([
        {"label": "control transport configured", "ok": transport_ok,
         "hint": "re-provision it to record a supported control transport"},
        {"label": "control URL configured", "ok": isinstance(control_url, str) and bool(control_url),
         "hint": "re-provision it to record the control URL"},
        {"label": "bearer token recorded" if token or remote.get("control_access") != "tailnet"
         else "tailnet member access recorded", "ok": authorized,
         "hint": "re-provision it to mint a replacement bearer token"},
    ])
    reachable = check_reachable(remote)
    checks.append({"label": "SSH reachable", "ok": reachable,
                   "hint": "check the VPS network path and SSH service"})
    if not (transport_ok and isinstance(control_url, str) and control_url and authorized and reachable):
        return checks

    parsed = urlsplit(control_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        checks.append({"label": "MCP endpoint reachable", "ok": False,
                       "hint": "re-provision it to repair the control URL"})
        return checks
    path = parsed.path.rstrip("/")
    endpoint = urlunsplit((parsed.scheme, parsed.netloc,
                           f"{path}/mcp" if path else "/mcp", "", ""))
    try:
        import urllib.error
        import urllib.request
        request = urllib.request.Request(endpoint, headers={
            **control_auth_headers(remote),
            "Accept": "application/json, text/event-stream",
        })
        try:
            # Doctor probes directly, while sharing the verified DNS fallback.
            with _control_urlopen(remote, request, timeout=10, direct=True) as response:
                status = response.status
        except urllib.error.HTTPError as error:
            status = error.code
        # A bare authenticated GET is not a complete MCP session. FastMCP may
        # return 400/405/406 after validating the route and bearer token; all
        # prove the control endpoint is reachable. 401, 404, and 5xx do not.
        endpoint_ok = status in {200, 204, 400, 405, 406}
    except Exception:
        endpoint_ok = False
    checks.append({"label": "MCP endpoint reachable", "ok": endpoint_ok,
                   "hint": f"run `./sb remote up {label}` and verify its route"})
    service_record = remote.get("mcp_service")
    if not isinstance(service_record, dict):
        checks.append({"label": "MCP service ownership", "ok": False,
                       "hint": f"run `./sb remote service migrate {label} --plan` and review the protected migration"})
        return checks
    try:
        service = remote_mcp_service_status(remote)
    except (RuntimeError, OSError, subprocess.SubprocessError):
        service = {"ownership": "unknown", "enabled": False, "active": False,
                   "linger": False, "listener_expected": False, "authenticated": False,
                   "probe_state": "unavailable",
                   "probe_error": "remote_service_probe_unavailable"}
    if service.get("probe_state", "complete") != "complete":
        probe_error = service.get("probe_error")
        if probe_error not in {
                "remote_service_probe_timeout",
                "remote_service_probe_transport_failed",
                "remote_service_probe_output_missing",
                "remote_service_probe_output_invalid",
                "systemd_unavailable", "timeout_command_unavailable",
                "systemctl_probe_timeout", "systemctl_probe_unavailable",
                "systemctl_probe_incomplete", "loginctl_probe_timeout",
                "loginctl_probe_unavailable"}:
            probe_error = "remote_service_probe_unavailable"
        checks.append({
            "label": "MCP service status", "ok": False,
            "hint": f"{probe_error}; retry `./sb remote service status {label}` after SSH/systemd responds",
        })
        return checks
    checks.extend(front_door_doctor_checks(remote))
    checks.extend([
        {"label": "MCP service ownership", "ok": service.get("ownership") == "proven",
         "hint": "review remote service status and run its confirmed migration if ownership is ambiguous"},
        {"label": "MCP reboot recovery", "ok": bool(service.get("enabled") and service.get("linger")),
         "hint": "enable the selected Sandbox user service and user lingering through confirmed migration"},
        {"label": "MCP listener scope", "ok": bool(service.get("listener_expected")),
         "hint": "inspect the selected service bind/port; public or unknown listeners are not accepted"},
        {"label": "MCP service authentication", "ok": bool(service.get("authenticated")),
         "hint": "inspect the selected service credential file and authenticated /mcp route"},
    ])
    return checks


def front_door_doctor_checks(remote: dict) -> list[dict]:
    """nginx front-door readiness; a Caddy remote contributes no rows."""
    from sandbox.hosting.front_door import FrontDoorError, front_door_mode
    try:
        if front_door_mode(remote) == "caddy":
            return []
    except FrontDoorError as exc:
        return [{"label": "front door mode", "ok": False, "hint": str(exc)}]
    from sandbox.hosting.front_door import nginx as nginx_edge
    try:
        report = nginx_edge.status(remote)
    except (FrontDoorError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
        return [{"label": "nginx front door", "ok": False,
                 "hint": f"probe failed: {redact_ssh_connection(str(exc), remote)[:300]}"}]
    return [
        {"label": "nginx front door active", "ok": bool(report["nginx_active"]),
         "hint": "the host nginx is not active; start it with the panel or systemctl"},
        {"label": "nginx configuration valid", "ok": bool(report["config_valid"]),
         "hint": "`nginx -t` fails; run `./sb remote edge <name>` to see invalid Sandbox routes"},
        {"label": "Sandbox nginx routes loaded", "ok": not report["unloaded_routes"],
         "hint": "re-apply the owning host: " + ", ".join(report["unloaded_routes"][:5])},
        {"label": "no panel hostname conflicts", "ok": not report["conflicts"],
         "hint": "a panel site now claims a Sandbox hostname; see `./sb remote edge <name>`"},
        {"label": "Sandbox certificates healthy", "ok": not report["certificate_problems"],
         "hint": "; ".join(report["certificate_problems"][:3])},
    ]


def deploy_target_slug(project_root) -> str:
    """The canonical slug used to derive a project's VPS-side deploy path."""
    sc = _core()
    root = Path(project_root)
    try:
        project = sc.load_project_config(str(root))
    except Exception:
        project = None
    runtime_type = project.get("kind") if isinstance(project, dict) else None
    chosen = project.get("deploySlug") if isinstance(project, dict) else None
    if chosen is not None:
        allowed = r"[a-z0-9][a-z0-9._-]{0,62}" if runtime_type == "compose" else r"[a-z0-9][a-z0-9_-]{0,62}"
        if not isinstance(chosen, str) or not re.fullmatch(allowed, chosen):
            dots = "dots, " if runtime_type == "compose" else ""
            raise ValueError(
                f"invalid deploySlug {chosen!r}; use lowercase letters, numbers, "
                f"{dots}hyphens or underscores (at most 63)"
            )
        return chosen
    if runtime_type == "compose":
        from sandbox.config.descriptors import compose_deploy_basename
        candidate = str(project.get("slug") or compose_deploy_basename(root.resolve())).strip().lower()
        if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,62}", candidate):
            raise ValueError(
                f"invalid Compose deployment name {candidate!r}; use lowercase "
                "letters, numbers, dots, hyphens, or underscores"
            )
        return candidate
    return sc._project_slug(None, root.name)


def validate_remote_sandbox_home(value: object) -> str:
    """Validate one canonical, bounded absolute POSIX Sandbox home."""
    if type(value) is not str or not 1 <= len(value) <= 4096:
        raise RemoteHomeInvalid()
    if any(ord(character) < 32 or ord(character) == 127 for character in value):
        raise RemoteHomeInvalid()
    if value == "/" or not value.startswith("/") or value.endswith("/"):
        raise RemoteHomeInvalid()
    components = value.split("/")[1:]
    if not components or any(component in {"", ".", ".."} for component in components):
        raise RemoteHomeInvalid()
    if posixpath.normpath(value) != value:
        raise RemoteHomeInvalid()
    return value


# Inside remote_home_cache(): each SSH endpoint's resolved home, asked once.
_HOME_CACHE: "contextvars.ContextVar[dict | None]" = contextvars.ContextVar(
    "sandbox_remote_home_cache", default=None)


@contextmanager
def remote_home_cache():
    """Resolve each remote's $SANDBOX_HOME at most once inside this block.

    One command (a deploy, a host or stack action, a job command, a
    server-cli dispatch) otherwise asks the same constant question over a
    fresh Tailnet SSH session several times, about two seconds each. The
    cache holds only the validated path, keyed by the exact SSH endpoint, and
    ends with the outermost block. A nested block reuses the open cache, so
    leaving it keeps what the outer block already resolved. Nothing outlives
    the command that opened it.
    """
    if _HOME_CACHE.get() is not None:
        yield
        return
    token = _HOME_CACHE.set({})
    try:
        yield
    finally:
        _HOME_CACHE.reset(token)


def _home_cache_key(remote) -> tuple | None:
    try:
        return tuple(ssh_command_args(remote, ""))
    except (TypeError, ValueError, KeyError, AttributeError, OSError):
        return None


def resolve_sandbox_home(remote: dict, *, timeout: int = 15, deadline: float | None = None) -> str:
    """The REAL, expanded absolute path of $SANDBOX_HOME on the remote --
    resolved once via SSH rather than left as a literal shell variable,
    since a git push URL needs a real path, not something only a remote
    shell would expand."""
    owner = _owner_host_target(remote)
    if owner is not None:
        return validate_remote_sandbox_home(owner.sandbox_home())
    cache = _HOME_CACHE.get()
    key = _home_cache_key(remote) if cache is not None else None
    if key is not None and key in cache:
        return cache[key]
    budget = {} if deadline is None else {"deadline": deadline}
    home = _resolve_sandbox_home_over_ssh(remote, timeout=timeout, **budget)
    if key is not None:
        cache[key] = home
    return home


# ssh's own connect or transport failures (exit 255) that a new session can
# clear, each with the fixed label shown instead of ssh's stderr, which names
# the host.
_TRANSIENT_SSH_FAILURES = (
    ("operation timed out", "ssh connection timed out"),
    ("connection timed out", "ssh connection timed out"),
    ("connection reset", "ssh connection reset"),
    ("broken pipe", "ssh connection broken"),
    ("connection closed by", "ssh connection closed"),
    ("kex_exchange_identification", "ssh key exchange failed"),
    ("ssh_exchange_identification", "ssh key exchange failed"),
    ("no route to host", "no route to host"),
    ("network is unreachable", "network unreachable"),
    ("temporary failure in name resolution", "temporary name resolution failure"),
)
# Pauses before the second and third attempt.
_HOME_RETRY_DELAYS = (0.5, 1.5)


def _transient_ssh_failure(res) -> str | None:
    """The fixed label of a retryable ssh connect/transport failure, else None."""
    if getattr(res, "returncode", None) != 255:
        return None
    text = getattr(res, "stderr", "")
    if isinstance(text, bytes):
        text = text.decode("utf-8", "replace")
    text = text.lower() if isinstance(text, str) else ""
    for needle, label in _TRANSIENT_SSH_FAILURES:
        if needle in text:
            return label
    return None


def _host_key_rejected(res) -> bool:
    """Whether ssh itself ended the connection over the host key."""
    text = getattr(res, "stderr", "")
    if isinstance(text, bytes):
        text = text.decode("utf-8", "replace")
    return (getattr(res, "returncode", None) == 255 and isinstance(text, str)
            and "host key verification failed" in text.lower())


def _resolve_sandbox_home_over_ssh(remote: dict, *, timeout: int, sleep=None,
                                   deadline: float | None = None) -> str:
    """One validated home path; transient ssh failures get two more tries.

    Only ssh's own connect/transport failures (exit 255 with a known message,
    after the tailnet refusal check) are retried; ssh's ConnectTimeout ends
    each of them well inside ``timeout``. A TimeoutExpired already spent the
    caller's whole budget and is raised at once, as are a tailnet policy
    refusal, a check prompt and a remote command failure.
    """
    from sandbox.remote_runtime import tailnet_ssh
    timeout = normalize_remote_push_timeout(timeout)
    pause = time.sleep if sleep is None else sleep
    attempts = len(_HOME_RETRY_DELAYS) + 1
    budget = {} if deadline is None else {"deadline": deadline}
    for attempt in range(1, attempts + 1):
        refusal = None
        try:
            res = ssh_run(
                remote, "echo ${SANDBOX_HOME:-$HOME/sandbox}", timeout=timeout, **budget
            )
        except subprocess.TimeoutExpired as exc:
            if tailnet_ssh.joined(remote) and tailnet_ssh.symptom(exc) == tailnet_ssh.CHECK_REQUIRED:
                refusal = tailnet_ssh.refusal_error(remote, tailnet_ssh.CHECK_REQUIRED)
            else:
                raise RemoteHomeResolutionTimeout(timeout) from exc
        if refusal is not None:
            raise refusal
        if res.returncode != 0:
            # Every SSH-only command resolves this home first, so a joined
            # remote's tailnet SSH refusal is classified here, once.
            refusal = tailnet_ssh.refusal_error(remote, tailnet_ssh.classify(
                remote, res, lambda: ssh_run(remote, tailnet_ssh.PROBE_COMMAND,
                                             timeout=tailnet_ssh.PROBE_TIMEOUT, **budget)))
            if refusal is not None:
                raise refusal
            if _host_key_rejected(res):
                raise RemoteHostKeyRejected()
            cause = _transient_ssh_failure(res)
            if cause is not None:
                if attempt >= attempts:
                    raise RemoteHomeResolutionTimeout(timeout, attempts=attempt, cause=cause)
                delay = _HOME_RETRY_DELAYS[attempt - 1]
                if deadline is not None and deadline - time.monotonic() <= delay:
                    raise RemoteHomeResolutionTimeout(timeout, attempts=attempt, cause=cause)
                pause(delay)
                continue
        break
    if res.returncode != 0 or type(res.stdout) is not str or not res.stdout:
        raise RemoteHomeUnresolved(
            f"could not resolve $SANDBOX_HOME on remote: "
            f"{_safe_remote_diagnostic(res, remote, limit=500)}"
            "; check the server with `sb remote readiness NAME`, then retry"
        )
    raw_home = res.stdout[:-1] if res.stdout.endswith("\n") else res.stdout
    return validate_remote_sandbox_home(raw_home)


def deploy_target_path(remote: dict, project_root, *, sandbox_home: str | None = None,
                       home_timeout: int = 15) -> str:
    """The REAL, resolved absolute VPS-side path for a project's deploy-target
    git repo: <resolved $SANDBOX_HOME>/deploy-src/<canonical-project-slug>."""
    home = sandbox_home
    if home is None:
        home = resolve_sandbox_home(remote, timeout=home_timeout)
    home = validate_remote_sandbox_home(home)
    slug = deploy_target_slug(project_root)
    return f"{home}/deploy-src/{slug}"


def remote_workspace_path(remote: dict, project_root, workspace_label: str) -> str:
    """Derive the deterministic remote copy path used by durable jobs.

    The path remains a valid plugin-project slug when its deployed tree is
    resolved by the co-located CLI. Keep this spelling aligned with
    ``RemoteJobTransport._prepare_workspace`` and remote lifecycle commands.
    """
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", workspace_label or ""):
        raise ValueError("invalid remote workspace label")
    suffix = hashlib.sha256(workspace_label.encode()).hexdigest()[:14]
    return f"{deploy_target_path(remote, project_root)}-workspace-{suffix}"


def remote_workspace_instance_name(project_root, workspace_label: str) -> str:
    """Name of the remote instance a project's workspace label runs in.

    The co-located CLI derives the instance name from the workspace directory
    name, so this is ``basename(remote_workspace_path(...))`` computed without
    contacting the remote.
    """
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", workspace_label or ""):
        raise ValueError("invalid remote workspace label")
    suffix = hashlib.sha256(workspace_label.encode()).hexdigest()[:14]
    return f"{deploy_target_slug(project_root)}-workspace-{suffix}"


def prepare_remote_workspace(remote: dict, project_root, workspace_label: str,
                             *, deployed_path: str | None = None) -> str:
    """Copy one deployed exact tree into a deterministic isolated workspace."""
    from sandbox.transports.remote_jobs import (
        OWNERSHIP_REPAIR_TIMEOUT, _materialization_failure, refresh_with_self_heal,
        workspace_refresh_command,
    )

    source = deployed_path or deploy_target_path(remote, project_root)
    target = remote_workspace_path(remote, project_root, workspace_label)
    sandbox_home, marker, _relative = source.partition("/deploy-src/")
    sandbox_root = (
        f"{sandbox_home}/sb-src" if marker and sandbox_home
        else posixpath.dirname(remote_sb_path(remote))
    )
    command = workspace_refresh_command(
        source, target, sandbox_root=sandbox_root,
    )
    result, _repaired = refresh_with_self_heal(
        lambda text: ssh_run(remote, text, timeout=OWNERSHIP_REPAIR_TIMEOUT + 60
                             if "repair-workspace-ownership" in text else 120),
        command, f"{sandbox_root}/sb", target)
    if result.returncode != 0:
        failure = _materialization_failure(getattr(result, "stdout", ""))
        raise RuntimeError("could not prepare remote workspace" +
                           (f": {failure[0]}" if failure else ""))
    return target


def remote_sb_path(remote: dict, *, deadline: float | None = None) -> str:
    """Path to the staged sandbox runtime's `sb` on the VPS."""
    budget = {} if deadline is None else {"deadline": deadline}
    return f"{resolve_sandbox_home(remote, **budget)}/sb-src/sb"


# The same path, expanded by the remote's own shell (one shell word).
_REMOTE_SB_WORD = '"${SANDBOX_HOME:-$HOME/sandbox}/sb-src/sb"'


def _remote_sb_word(remote: dict) -> str | None:
    """The staged ``sb`` as a word the remote shell expands, or None.

    A read-only command that needs nothing else from $SANDBOX_HOME goes out at
    once with it, instead of after one round trip that asks for the path. None
    when the path is known without asking: an owner target, or a home this
    command already resolved.
    """
    if _owner_host_target(remote) is not None:
        return None
    cache = _HOME_CACHE.get()
    if cache is not None and _home_cache_key(remote) in cache:
        return None
    return _REMOTE_SB_WORD


# RemoteJobTransport looks for this on the path policy it is given.
remote_sb_path.shell_word = _remote_sb_word


def _control_request_by(deadline: float, *args, **kwargs) -> dict:
    """``_remote_control_request`` that gives up at one absolute monotonic time.

    A socket timeout restarts with every byte that arrives, so it does not bound
    a slow answer. The request runs on a thread. At the deadline its connection
    is shut down, so its read fails and the thread ends.
    """
    watch = _ControlWatch()
    # One (answer, error) pair, added in one step: whole or not there.
    outcome: list = []

    def run():
        _CONTROL_WATCH.set(watch)
        try:
            outcome.append((_remote_control_request(*args, **kwargs), None))
        except BaseException as exc:  # noqa: BLE001 - raised again by the caller, if it still waits
            outcome.append((None, exc))

    worker = threading.Thread(target=contextvars.copy_context().run, args=(run,),
                              name="sb-control-read", daemon=True)
    try:
        worker.start()
        worker.join(max(0.0, deadline - time.monotonic()))
        finished = list(outcome)
    finally:
        watch.end()
    if not finished:
        raise TimeoutError("the control read budget expired")
    answer, error = finished[0]
    if error is not None:
        raise error
    return answer


def _control_job_read(remote: dict, argv: list[str], timeout: float,
                      deadline: float | None = None):
    """A job read answered by the control service, or None: ask over SSH."""
    if type(remote) is not dict or remote.get("joined") is not True:
        return None
    from sandbox.remote_runtime import job_read
    request = (_remote_control_request if deadline is None
               else functools.partial(_control_request_by, deadline))
    return job_read.read(remote, argv, timeout=timeout, request=request)


remote_sb_path.control_read = _control_job_read


def deploy_repo_init_command(target: str) -> str:
    """Shell that creates the deploy-target repo once, safe to run concurrently.

    Two job starts from one project at the same moment both saw no ``.git``
    and both ran ``git init``; the loser failed copying the hook templates
    (feedback 6e9eb390). A per-repo ``flock`` serializes the check and init
    where flock exists, and there a failed init is a failure. Without flock a
    failed init still passes once the winner's ``.git`` is there. Every check and
    write names ``.git`` itself, so a repository in a parent folder (a dotfiles
    ``$HOME``) is never read or changed.
    """
    quoted_target = shlex.quote(target)
    lock = shlex.quote(f"{posixpath.dirname(target)}/.{posixpath.basename(target)}.init.lock")
    git = "git --git-dir=.git"
    deny = f'[ "$({git} config --get receive.denyCurrentBranch)" = ignore ]'
    return (
        f"mkdir -p {quoted_target} && cd {quoted_target} && "
        f"if command -v flock >/dev/null 2>&1; then "
        f"exec 9>>{lock} && flock -w 60 9 && {{ [ -d .git ] || git init -q; }} && "
        f"{{ {deny} || {git} config receive.denyCurrentBranch ignore; }}; "
        f"else {{ [ -d .git ] || git init -q 2>/dev/null || "
        f"{{ sleep 1; [ -d .git ] && {git} rev-parse --git-dir >/dev/null; }}; }} && "
        f"{{ {deny} || {git} config receive.denyCurrentBranch ignore 2>/dev/null || "
        f"{{ sleep 1; {deny}; }}; }}; fi"
    )


def ensure_deploy_repo(remote: dict, project_root, *, sandbox_home: str | None = None,
                       home_timeout: int = 15) -> str:
    """Lazily create the deploy-target git repo on first deploy to this remote
    (NOT during `provision`, which is machine-level, not project-level). Safe
    to call every deploy. Pushes update Git objects/refs only. Working tree
    publication belongs exclusively to update_target_to's source lease. Returns the
    resolved absolute path (see deploy_target_path)."""
    target = deploy_target_path(
        remote, project_root, sandbox_home=sandbox_home,
        home_timeout=home_timeout,
    )
    res = ssh_run(remote, deploy_repo_init_command(target), timeout=90)
    if res.returncode != 0:
        raise RuntimeError(
            f"could not prepare deploy-target repo on remote: "
            f"{_safe_remote_diagnostic(res, remote, limit=500)}"
        )
    return target


def _last_json(stdout: str, *, redact: bool = True) -> dict | None:
    """Parse the last JSON object printed by a remote command.

    Redaction is the default and the only path callers should use for a whole
    document. ``redact=False`` exists for the narrow case of lifting ONE field
    the operator explicitly asked for (``sb ensure --reveal-login``); the
    caller must merge that field into an otherwise redacted payload rather
    than forwarding the raw document.
    """
    for line in reversed((stdout or "").splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict):
            if not redact:
                return data
            sanitized = redact_structure(data)
            return sanitized if isinstance(sanitized, dict) else None
    return None


REMOTE_ENSURE_TIMEOUT_SECONDS = 300
REMOTE_ENSURE_KILL_GRACE_SECONDS = 30
REMOTE_ENSURE_CLIENT_TIMEOUT_SECONDS = (
    REMOTE_ENSURE_TIMEOUT_SECONDS + REMOTE_ENSURE_KILL_GRACE_SECONDS + 15
)


def ensure_remote_instance(remote: dict, target_path: str, label: str | None = None, *,
                           creation_context=None, expected_incarnation=None) -> dict:
    """Run remote `sb ensure` for the deployed project and parse its JSON
    result. This is the missing second half after code deploy: it creates or
    refreshes the WordPress instance on the VPS itself."""
    sb = remote_sb_path(remote)
    label_arg = f" --label {shlex.quote(label)} --create" if label else ""
    if creation_context is not None:
        from sandbox.server_config.models import validate_creation_context
        creation_context = validate_creation_context(creation_context)
        selected_label = label or 'default'
        if creation_context['label'] != selected_label:
            raise ValueError('creation_request_conflict')
        label_arg = ' --label ' + shlex.quote(selected_label)
        if creation_context['intent_fields']['create_allowed']:
            label_arg += ' --create'
    # This command already runs on the selected VPS.  A remote-first project
    # config must not make this nested ensure resolve its named remote again:
    # the VPS owns only its co-located runtime registry.
    ensure = (
        f"{shlex.quote(sb)} ensure --local --project-dir {shlex.quote(target_path)}"
        f"{label_arg} --json"
        + _creation_transport_args(creation_context, expected_incarnation)
    )
    # Bound the command on the VPS, not just the local SSH client. `exec`
    # keeps the timeout supervisor in the session's foreground process group;
    # it terminates the child after the grace period even when a client drops.
    cmd = (
        "exec timeout --signal=TERM "
        f"--kill-after={REMOTE_ENSURE_KILL_GRACE_SECONDS}s "
        f"{REMOTE_ENSURE_TIMEOUT_SECONDS}s {ensure}"
    )
    try:
        res = ssh_run(remote, cmd, timeout=REMOTE_ENSURE_CLIENT_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired as exc:
        if creation_context is not None:
            return {'ok': False, 'schema_version': 1, 'error': {'code': 'creation_request_unknown'}}
        raise RuntimeError(
            f"remote instance ensure timed out after {REMOTE_ENSURE_TIMEOUT_SECONDS}s"
        ) from exc
    data = _last_json(res.stdout or "")
    if creation_context is not None:
        if len((res.stdout or '').encode()) > 65536 or not isinstance(data, dict):
            return {'ok': False, 'schema_version': 1, 'error': {'code': 'creation_request_unknown'}}
        if data.get('ok') is False:
            return data
        if res.returncode:
            return {'ok': False, 'schema_version': 1, 'error': {'code': 'creation_request_unknown'}}
        from sandbox.server_config.models import validate_creation_receipt
        try:
            receipt = validate_creation_receipt(data.get('creation_receipt'))
            if any(receipt[key] != creation_context[key] for key in ('operation_id', 'request_id', 'job_id', 'intent_digest', 'project_identity', 'project_root_digest', 'label')):
                raise ValueError('creation_request_conflict')
            if expected_incarnation is not None and receipt['instance_incarnation_id'] != expected_incarnation:
                raise ValueError('instance_incarnation_changed')
        except (ValueError, TypeError, KeyError):
            return {'ok': False, 'schema_version': 1, 'error': {'code': 'creation_request_unknown'}}
        return data
    if res.returncode == 124:
        raise RuntimeError(
            f"remote instance ensure timed out after {REMOTE_ENSURE_TIMEOUT_SECONDS}s"
        )
    if res.returncode != 0 or not data:
        raise RuntimeError(
            f"could not ensure remote instance: "
            f"{_safe_remote_diagnostic(res, remote, limit=2000)}"
        )
    return data


def reconcile_remote_instance(remote: dict, target_path: str,
                              label: str | None = None, *, creation_context=None,
                              expected_incarnation=None) -> dict:
    """Apply the deployed WordPress config before post-deploy activation.

    ``ensure`` deliberately fast-returns for a reachable ready instance. A
    deploy can still change local-plugin paths and therefore the Compose bind
    mounts, so the remote deploy flow must run the existing non-destructive
    apply operation before expecting the deployed plugin to be visible.
    """
    if creation_context is not None:
        if expected_incarnation is None:
            raise ValueError('instance_incarnation_required')
        proof = read_remote_creation_receipt(remote, target_path, label,
            creation_context=creation_context, expected_incarnation=expected_incarnation)
        if not proof.get('ok'):
            return proof
    sb = remote_sb_path(remote)
    label_arg = f" --label {shlex.quote(label)}" if label else ""
    apply = (
        f"{shlex.quote(sb)} apply --project-dir {shlex.quote(target_path)}"
        f"{label_arg} --json"
        + _creation_transport_args(creation_context, expected_incarnation)
    )
    cmd = (
        "exec timeout --signal=TERM "
        f"--kill-after={REMOTE_ENSURE_KILL_GRACE_SECONDS}s "
        f"{REMOTE_ENSURE_TIMEOUT_SECONDS}s {apply}"
    )
    try:
        res = ssh_run(remote, cmd, timeout=REMOTE_ENSURE_CLIENT_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            f"remote instance apply timed out after {REMOTE_ENSURE_TIMEOUT_SECONDS}s"
        ) from exc
    data = _last_json(res.stdout or "")
    if res.returncode == 124:
        raise RuntimeError(
            f"remote instance apply timed out after {REMOTE_ENSURE_TIMEOUT_SECONDS}s"
        )
    if res.returncode != 0 or not data:
        raise RuntimeError(
            "could not reconcile remote instance: "
            f"{_safe_remote_diagnostic(res, remote, limit=2000)}"
        )
    return data


def activate_remote_plugin(remote: dict, target_path: str, instance: str,
                           plugin_slug: str) -> None:
    """Activate an ad-hoc root plugin without replacing a reconciled source link."""
    home = resolve_sandbox_home(remote)
    wp_plugins = f"{home}/runtime/wp-{instance}/wp-content/plugins"
    plugin_path = f"{wp_plugins}/{plugin_slug}"
    sb = remote_sb_path(remote)
    link = shlex.quote(plugin_path)
    target = shlex.quote(target_path)
    different_binding = f'[ -L {link} ] && [ "$(readlink {link})" != {target} ]'
    already_bound = 43
    target_php = json.dumps(str(target_path))
    probe = (
        f"if {different_binding}; then exit {already_bound}; fi; "
        f"{shlex.quote(sb)} --instance {shlex.quote(instance)} wp eval "
        f"{shlex.quote(f'exit( is_dir( {target_php} ) ? 0 : 42 );')} "
        "--skip-plugins --skip-themes"
    )
    probe_res = ssh_run(remote, probe, timeout=60)
    if probe_res.returncode == already_bound:
        return
    if probe_res.returncode != 0:
        raise RuntimeError(
            "remote plugin source mount is unavailable: "
            f"instance={instance}, target={target_path}, plugin={plugin_slug}; "
            "transfer the primary sandbox descriptor and run "
            "`sb apply --project-dir <remote-project-dir>` before activation"
        )
    cmd = (
        "set -e; "
        f"mkdir -p {shlex.quote(wp_plugins)}; "
        f"if {different_binding}; then exit 0; fi; "
        f"if [ ! -L {link} ]; then "
        f"if [ -e {link} ]; then "
        "echo 'refusing to replace a materialized plugin directory' >&2; exit 65; fi; "
        f"ln -sT -- {target} {link}; fi; "
        f"cd {target}; "
        f"{shlex.quote(sb)} --instance {shlex.quote(instance)} "
        f"wp plugin activate {shlex.quote(plugin_slug)}"
    )
    res = ssh_run(remote, cmd, timeout=120)
    if res.returncode != 0:
        raise RuntimeError(
            f"could not activate remote plugin {plugin_slug}: "
            f"{_safe_remote_diagnostic(res, remote, limit=1000)}"
        )


def list_remote_instances(remote: dict, target_path: str | None = None) -> list[dict]:
    """Return the bounded public instance inventory from one selected remote."""
    sb = remote_sb_path(remote)
    project_arg = (
        f" --project-dir {shlex.quote(target_path)}" if target_path else ""
    )
    res = ssh_run(
        remote,
        f"{shlex.quote(sb)} instances{project_arg} --json",
        timeout=60,
    )
    data = _last_json(res.stdout or "")
    rows = data.get("instances") if isinstance(data, dict) else None
    if res.returncode != 0 or not isinstance(rows, list):
        raise RuntimeError(
            "could not list remote Sandbox instances: "
            f"{_safe_remote_diagnostic(res, remote, limit=1000)}"
        )
    # A remote is an untrusted document boundary. Keep the inventory schema
    # explicit so autologin URLs, bearer-equivalent tokens, or future private
    # runtime fields cannot be relayed into durable controller output.
    public_fields = {
        "name", "running", "status", "wordpress_port", "mailpit_port",
        "url", "admin_url", "domain", "server", "mcp_server", "project",
        "label", "focus", "root", "is_default", "registered",
    }
    return [
        {key: value for key, value in row.items() if key in public_fields}
        for row in rows if isinstance(row, dict)
    ]


def default_instance_domain(label: str, project_slug: str,
                            base_domain: str | None = None) -> str:
    """Public per-instance hostname, ``<label>-<slug>.<base>``, for example
    default-my-plugin.sandbox.example.com. ``base_domain`` defaults to this
    machine's ``hosting.public_base_domain``; unset refuses."""
    from sandbox.config.public_domain import configured_public_base_domain, normalize_base_domain
    safe_label = re.sub(r"[^a-z0-9-]+", "-", (label or "default").lower()).strip("-")
    safe_slug = re.sub(r"[^a-z0-9-]+", "-", (project_slug or "project").lower()).strip("-")
    safe_label = safe_label or "default"
    safe_slug = safe_slug or "project"
    base = normalize_base_domain(base_domain) if base_domain else configured_public_base_domain()
    return f"{safe_label}-{safe_slug}.{base}"


def rewrite_instance_url(original_url: str | None, public_url: str,
                         default_path: str = "/") -> str:
    """Rewrite an instance URL (including query string) onto its public base URL."""
    public = urlsplit(public_url)
    original = urlsplit(original_url or "")
    path = original.path or default_path
    return urlunsplit((
        public.scheme,
        public.netloc,
        path,
        original.query,
        original.fragment,
    ))


def _validate_hostname(hostname: str, what: str) -> str:
    hostname = (hostname or "").strip()
    if (
        not hostname or "/" in hostname or ":" in hostname
        or not re.fullmatch(r"[A-Za-z0-9.-]+", hostname)
        or hostname.startswith(".") or hostname.endswith(".")
    ):
        raise ValueError(f"{what} must be a bare hostname")
    return hostname


def _caddy_proxy_site(hostname: str, port: int, robots: str = "deny", incarnation=None) -> str:
    # Preview and control routes are publicly resolvable (a real DNS record on a
    # real zone) but are throwaway staging surfaces, often carrying an autologin
    # URL — nothing here should ever reach a search index. So /robots.txt is
    # answered by Caddy with a blanket Disallow ahead of the proxy, in a
    # `handle` so the two are mutually exclusive routes. Callers with a genuinely
    # public route pass robots="allow".
    # The body is a Caddyfile quoted string spanning real newlines: `respond`
    # emits a `\n` escape literally, so the two-line policy has to BE two lines.
    robots_block = (
        "    handle /robots.txt {\n"
        "        header Content-Type \"text/plain; charset=utf-8\"\n"
        "        respond \"User-agent: *\nDisallow: /\n\" 200\n"
        "    }\n"
        if robots == "deny" else ""
    )
    # Spec 081: the same routes also say "do not index" on every response.
    noindex = ("    header {\n        defer\n        X-Robots-Tag \"noindex, nofollow, noarchive\"\n    }\n"
               if robots == "deny" else "")
    proxy = f"    reverse_proxy 127.0.0.1:{int(port)}\n"
    body = (f"{noindex}{robots_block}    handle {{\n    {proxy}    }}\n"
            if robots_block else proxy)
    binding = ''
    if incarnation is not None:
        if not isinstance(incarnation, str) or re.fullmatch(r'inc_[0-9a-f]{32}', incarnation) is None:
            raise ValueError('instance_incarnation_required')
        binding = f'# Sandbox preview incarnation {incarnation}\n'
    return f"{binding}{hostname} {{\n{body}}}\n"


def _caddy_proxy_command(
    hostname: str,
    port: int,
    conf_prefix: str,
    *,
    reject_managed_host: bool = False,
    robots: str = "deny",
    incarnation=None,
) -> str:
    site_q = shlex.quote(_caddy_proxy_site(hostname, port, robots, incarnation))
    file_q = shlex.quote(f"/etc/caddy/conf.d/{conf_prefix}-{hostname}.caddy")
    managed_host_guard = ""
    if reject_managed_host:
        hostname_pattern = shlex.quote(
            rf"^[[:space:]]*{re.escape(hostname)}[[:space:]]*\{{"
        )
        managed_host_guard = (
            f"if $SUDO grep -l -E {hostname_pattern} "
            "/etc/caddy/conf.d/sandbox-host-*.caddy >/dev/null 2>&1; then "
            "echo 'hostname is managed by permanent Sandbox hosting; "
            "use sb host apply instead' >&2; exit 65; fi; "
        )
    return (
        "set -e; "
        "if [ \"$(id -u)\" = 0 ]; then SUDO=; else SUDO=sudo; fi; "
        f"{managed_host_guard}"
        "if ! command -v caddy >/dev/null 2>&1; then "
        "$SUDO apt-get update -qq && $SUDO apt-get install -y caddy; "
        "fi; "
        "$SUDO install -d -m 0755 /etc/caddy/conf.d; "
        "if [ ! -f /etc/caddy/Caddyfile ]; then "
        "printf '%s\n' 'import /etc/caddy/conf.d/*.caddy' | "
        "$SUDO tee /etc/caddy/Caddyfile >/dev/null; "
        "elif ! $SUDO grep -q 'import /etc/caddy/conf.d/\\*.caddy' "
        "/etc/caddy/Caddyfile; then "
        "printf '\n%s\n' 'import /etc/caddy/conf.d/*.caddy' | "
        "$SUDO tee -a /etc/caddy/Caddyfile >/dev/null; "
        "fi; "
        f"printf '%s' {site_q} | $SUDO tee {file_q} >/dev/null; "
        "$SUDO caddy validate --config /etc/caddy/Caddyfile; "
        "$SUDO systemctl enable --now caddy; "
        "$SUDO systemctl reload caddy"
    )


def _require_front_door(remote: dict, capability: str) -> str:
    from sandbox.hosting.front_door import require_capability
    return require_capability(remote, capability)


def _instance_route_command(domain: str, command: str) -> str:
    lock = f'/etc/caddy/conf.d/.sandbox-instance-{domain}.lock'
    return ('if [ "$(id -u)" = 0 ]; then SUDO=; else SUDO=sudo; fi; '
            '$SUDO install -d -m 0755 /etc/caddy/conf.d; '
            f'$SUDO flock {shlex.quote(lock)} sh -c {shlex.quote(command)}')


def verify_instance_https_route(remote, domain: str, port: int, *, incarnation=None) -> None:
    mode = _require_front_door(remote, 'instance_routes')
    domain = _validate_hostname(domain, 'remote instance domain')
    if mode == 'nginx':
        from sandbox.hosting.front_door import FrontDoorError, nginx as nginx_front_door
        if not incarnation:
            raise FrontDoorError(
                'front_door_incarnation_required',
                'nginx instance routes require an exact instance incarnation id',
            )
        listed = nginx_front_door.list_instance_routes(remote)
        matched = nginx_front_door.select_instance_routes(listed.get('routes') or [], incarnation)
        if not any(domain in (row.get('hostnames') or []) and row.get('port') == int(port) for row in matched):
            raise RuntimeError('preview_route_custody_mismatch')
        return
    digest = hashlib.sha256(_caddy_proxy_site(domain, port, incarnation=incarnation).encode()).hexdigest()
    path = f'/etc/caddy/conf.d/sandbox-instance-{domain}.caddy'
    command = f'test "$(sha256sum {shlex.quote(path)} | cut -d " " -f 1)" = {digest}'
    result = ssh_run(remote, _instance_route_command(domain, command), timeout=30)
    if result.returncode:
        raise RuntimeError('preview_route_custody_mismatch')


def configure_instance_https_route(remote: dict, domain: str, port: int, *,
                                   incarnation=None, instance_name: str | None = None) -> None:
    """Route a preview hostname through the remote front door unless permanent hosting owns it."""
    mode = _require_front_door(remote, "instance_routes")
    domain = _validate_hostname(domain, "remote instance domain")
    if mode == "nginx":
        from sandbox.hosting.front_door import FrontDoorError, nginx as nginx_front_door
        if not incarnation:
            raise FrontDoorError(
                "front_door_incarnation_required",
                "nginx instance routes require an exact instance incarnation id",
            )
        resolved_name = instance_name or domain.split(".", 1)[0]
        nginx_front_door.configure_instance_route(
            remote,
            incarnation_id=incarnation,
            instance_name=resolved_name,
            hostnames=[domain],
            port=int(port),
        )
        return
    cmd = _caddy_proxy_command(
        domain,
        port,
        "sandbox-instance",
        reject_managed_host=True,
        incarnation=incarnation,
    )
    res = ssh_run(remote, _instance_route_command(domain, cmd), timeout=120)
    if res.returncode != 0:
        raise RuntimeError(
            f"could not configure remote instance HTTPS route: "
            f"{_safe_remote_diagnostic(res, remote, limit=1000)}"
        )


class _RemoteCommandFailed(RuntimeError):
    """A remote command that ran and exited non-zero; ``returncode`` is its status."""
    def __init__(self, returncode, message):
        self.returncode = returncode
        super().__init__(message)


def remove_instance_https_route(remote: dict, domain: str, *, expected_port=None, incarnation=None) -> None:
    """Remove only Sandbox's front-door fragment for one public instance route."""
    mode = _require_front_door(remote, "instance_routes")
    domain = _validate_hostname(domain, "remote instance domain")
    if mode == "nginx":
        from sandbox.hosting.front_door import FrontDoorError, nginx as nginx_front_door
        if not incarnation:
            raise FrontDoorError(
                "front_door_incarnation_required",
                "nginx instance routes require an exact instance incarnation id",
            )
        nginx_front_door.remove_instance_route(remote, incarnation)
        return
    path = f"/etc/caddy/conf.d/sandbox-instance-{domain}.caddy"
    guard = ''
    if expected_port is not None:
        if type(expected_port) is not int or not 1 <= expected_port <= 65535:
            raise ValueError('invalid remote instance port')
        digest = hashlib.sha256(_caddy_proxy_site(domain, expected_port, incarnation=incarnation).encode()).hexdigest()
        guard = f'test "$(sha256sum {shlex.quote(path)} | cut -d " " -f 1)" = {digest}; '
    cmd = (
        "set -e; "
        "if [ \"$(id -u)\" = 0 ]; then SUDO=; else SUDO=sudo; fi; "
        f"{guard}$SUDO rm -f {shlex.quote(path)}; "
        "$SUDO caddy validate --config /etc/caddy/Caddyfile; "
        "$SUDO systemctl reload caddy"
    )
    res = ssh_run(remote, _instance_route_command(domain, cmd), timeout=120)
    if res.returncode != 0:
        raise _RemoteCommandFailed(res.returncode,
            f"could not remove remote instance HTTPS route: "
            f"{_safe_remote_diagnostic(res, remote, limit=1000)}"
        )


def instance_route_hosts(remote: dict, port: int, *, incarnation: str | None = None) -> list[str]:
    """Hostnames whose Sandbox instance route currently proxies to `port` (Caddy) or `incarnation` (nginx)."""
    if not isinstance(port, int) or not 1 <= port <= 65535:
        raise ValueError("invalid remote instance port")
    mode = _require_front_door(remote, "instance_routes")
    if mode == "nginx":
        from sandbox.hosting.front_door import FrontDoorError, nginx as nginx_front_door
        if not incarnation:
            raise FrontDoorError(
                "front_door_incarnation_required",
                "nginx instance routes require an exact instance incarnation id",
            )
        listed = nginx_front_door.list_instance_routes(remote)
        return nginx_front_door.instance_route_hostnames(listed.get("routes") or [], incarnation)
    cmd = (
        "if [ \"$(id -u)\" = 0 ]; then SUDO=; else SUDO=sudo; fi; "
        f"$SUDO grep -l -F {shlex.quote(f'reverse_proxy 127.0.0.1:{int(port)}')} "
        "/etc/caddy/conf.d/sandbox-instance-*.caddy 2>/dev/null || true"
    )
    res = ssh_run(remote, cmd, timeout=60)
    if res.returncode != 0:
        raise RuntimeError(
            "could not read remote instance routes: "
            f"{_safe_remote_diagnostic(res, remote, limit=1000)}"
        )
    hosts = []
    for line in (res.stdout or "").splitlines():
        name = line.strip().rsplit("/", 1)[-1]
        if not name.startswith("sandbox-instance-") or not name.endswith(".caddy"):
            continue
        host = name[len("sandbox-instance-"):-len(".caddy")]
        try:
            hosts.append(_validate_hostname(host, "remote instance domain"))
        except ValueError:
            continue
    return hosts


def validate_remote_delete_name(name: str) -> None:
    # WordPress names can contain underscores. Compose workspace IDs can
    # have a 38-character family followed by -workspace- and 14 hex digits.
    if not isinstance(name, str) or not re.fullmatch(
            r"[a-z0-9](?:[a-z0-9_-]{0,30}|[a-z0-9-]{0,62})", name):
        raise ValueError("invalid remote Sandbox instance name")


def delete_remote_instance(remote: dict, instance_name: str, *,
                           creation_context=None, expected_incarnation=None) -> None:
    """Delete precisely one named remote Sandbox instance and its Docker data."""
    validate_remote_delete_name(instance_name)
    sb = remote_sb_path(remote)
    if (creation_context is None) != (expected_incarnation is None):
        raise ValueError('conditional_instance_delete_requires_context_and_incarnation')
    conditional = _creation_transport_args(creation_context, expected_incarnation)
    # Older receivers reject the required options; never retry by name.
    res = ssh_run(remote, f"{shlex.quote(sb)} instance delete {shlex.quote(instance_name)} --yes --local" + conditional, timeout=300)
    if res.returncode != 0:
        raise _RemoteCommandFailed(res.returncode,
            f"could not delete remote Sandbox instance: "
            f"{_safe_remote_diagnostic(res, remote, limit=1000)}"
        )


def delete_remote_instance_for_label(remote: dict, target_path: str, label: str) -> bool:
    """Delete the remote instance currently registered for one project label.

    A failed `ensure` may create its registry entry before it can return the
    instance record to the caller. Resolve the name through the CLI's JSON
    inventory so preview rollback still removes that partial stack.
    """
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,30}", label or ""):
        raise ValueError("invalid remote Sandbox instance label")
    rows = list_remote_instances(remote, target_path)
    instance = next(
        (row.get("name") for row in rows
         if isinstance(row, dict) and row.get("label") == label),
        None,
    )
    if not instance:
        return False
    delete_remote_instance(remote, str(instance))
    return True


def _creation_transport_args(context, expected_incarnation=None):
    if context is None:
        if expected_incarnation is not None:
            raise ValueError('creation_context_required')
        return ''
    from sandbox.server_config.models import validate_creation_context
    context = validate_creation_context(context)
    suffix = ' --creation-context-json ' + shlex.quote(json.dumps(context, separators=(',', ':')))
    if expected_incarnation is not None:
        if not re.fullmatch(r'inc_[0-9a-f]{32}', expected_incarnation):
            raise ValueError('creation_context_invalid')
        suffix += ' --expected-incarnation ' + shlex.quote(expected_incarnation)
    return suffix


def _remote_creation_query(remote, target_path, label, mode, *, context=None, expected_incarnation=None, prepare=None, kind=None, runtime_mode="compose"):
    command = shlex.join([remote_sb_path(remote), 'ensure', '--local', '--project-dir', target_path,
                          '--label', label or 'default', '--json', mode])
    if kind is not None:
        if kind not in {'wordpress', 'compose'} or runtime_mode != 'compose':
            raise ValueError('unsupported_capability')
        command += ' --creation-kind ' + shlex.quote(kind) + ' --creation-runtime-mode compose'
    if prepare is not None:
        command += ' ' + shlex.quote(json.dumps(prepare, separators=(',', ':')))
    command += _creation_transport_args(context, expected_incarnation)
    try:
        result = ssh_run(remote, command, timeout=30)
        raw = result.stdout or ''
        if len(raw.encode()) > 16384:
            raise ValueError('creation_transport_invalid')
        value = _last_json(raw)
        if not isinstance(value, dict) or value.get('schema_version') != 1:
            raise ValueError('creation_capability_unsupported')
        if result.returncode and value.get('ok'):
            raise ValueError('creation_transport_invalid')
        return value
    except (subprocess.TimeoutExpired, ValueError, OSError):
        return {'ok': False, 'schema_version': 1, 'error': {'code': 'creation_request_unknown'}}


def remote_creation_capability(remote, target_path, label=None, *, kind=None, runtime_mode='compose'):
    return _remote_creation_query(remote, target_path, label, '--creation-capability', kind=kind, runtime_mode=runtime_mode)


def prepare_creation_context(remote, target_path, label=None, *, operation_id, request_id,
                             job_id=None, delivery_intent_digest, target_scope_digest,
                             create_allowed=False):
    from sandbox.server_config.models import validate_creation_context
    result = _remote_creation_query(remote, target_path, label, '--creation-prepare-json',
        prepare={'delivery_intent_digest': delivery_intent_digest,
                 'target_scope_digest': target_scope_digest, 'create_allowed': create_allowed})
    if not result.get('ok'):
        return result
    fields = result['intent_fields']
    context = {'schema_version': 1, 'operation_id': operation_id, 'request_id': request_id,
        'job_id': job_id, 'intent_digest': result['intent_digest'], 'intent_fields': fields,
        **{key: fields[key] for key in ('project_identity', 'project_root_digest', 'label')}}
    return {'ok': True, 'schema_version': 1, 'creation_context': validate_creation_context(context)}


def read_remote_creation_receipt(remote, target_path, label=None, *, creation_context,
                                 expected_incarnation=None):
    from sandbox.server_config.models import validate_creation_context, validate_creation_receipt
    context = validate_creation_context(creation_context)
    result = _remote_creation_query(remote, target_path, label, '--creation-receipt',
        context=context, expected_incarnation=expected_incarnation)
    if result.get('ok'):
        receipt = validate_creation_receipt(result.get('creation_receipt'))
        if any(receipt[key] != context[key] for key in ('operation_id', 'request_id', 'job_id', 'intent_digest', 'project_identity', 'project_root_digest', 'label')):
            raise ValueError('creation_request_conflict')
        if expected_incarnation is not None and receipt['instance_incarnation_id'] != expected_incarnation:
            raise ValueError('instance_incarnation_changed')
        return {'ok': True, 'schema_version': 1, 'creation_receipt': receipt,
                'instance': receipt['instance_id'], 'instance_incarnation_id': receipt['instance_incarnation_id'],
                'lookup_only': True}
    return result


def set_remote_instance_url(remote: dict, target_path: str, instance_name: str,
                            url: str, *, label=None, creation_context=None,
                            expected_incarnation=None):
    if creation_context is None:
        return _set_remote_instance_url_legacy(remote, target_path, instance_name, url)
    from sandbox.server_config.models import validate_creation_context, validate_url_mutation_result
    from sandbox.server_config.creation_requests import now
    context = validate_creation_context(creation_context)
    if expected_incarnation is None:
        raise ValueError('instance_incarnation_required')
    payload = json.dumps({'instance_id': instance_name, 'url': url}, separators=(',', ':'))
    if len(payload.encode()) > 4096:
        raise ValueError('public_url_invalid')
    result = {'operation_id': context['operation_id'], 'request_id': context['request_id'],
        'target_digest': context['intent_fields']['target_scope_digest'],
        'expected_incarnation': expected_incarnation, 'observed_incarnation': None,
        'before_observed_at': None, 'writes': {'home': 'unknown', 'siteurl': 'unknown'},
        'readback': {'home': None, 'siteurl': None}, 'finished_at': None,
        'result_code': 'remote_instance_url_incomplete'}
    command = shlex.join([remote_sb_path(remote), 'ensure', '--local', '--project-dir', target_path,
        '--label', label or 'default', '--json', '--creation-url-json', payload])
    command += _creation_transport_args(context, expected_incarnation)
    command = 'exec timeout --signal=TERM --kill-after=5s 120s ' + command
    try:
        response = ssh_run(remote, command, timeout=130)
        raw = response.stdout or ''
        value = _last_json(raw) if len(raw.encode()) <= 16384 else None
        if not isinstance(value, dict) or set(value) != set(result):
            raise ValueError('creation_transport_invalid')
        if any(value[key] != result[key] for key in ('operation_id', 'request_id', 'target_digest', 'expected_incarnation')):
            raise ValueError('creation_request_conflict')
        if value['observed_incarnation'] not in {None, expected_incarnation}:
            raise ValueError('instance_incarnation_changed')
        if not isinstance(value['writes'], dict) or set(value['writes']) != {'home', 'siteurl'} or any(state not in {'attempted', 'succeeded', 'failed', 'unknown', 'not_applicable'} for state in value['writes'].values()):
            raise ValueError('creation_transport_invalid')
        if not isinstance(value['readback'], dict) or set(value['readback']) != {'home', 'siteurl'} or any(type(state) not in {bool, type(None)} for state in value['readback'].values()):
            raise ValueError('creation_transport_invalid')
        if value['result_code'] not in {'remote_instance_url_verified', 'remote_instance_url_incomplete', 'instance_incarnation_changed'}:
            raise ValueError('creation_transport_invalid')
        if value['result_code'] == 'remote_instance_url_verified' and (response.returncode or value['observed_incarnation'] != expected_incarnation or not all(state == 'succeeded' for state in value['writes'].values()) or not all(value['readback'].values())):
            raise ValueError('creation_transport_invalid')
        return validate_url_mutation_result(value)
    except (ValueError, TypeError, KeyError, RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
        if str(exc) == 'instance_incarnation_changed':
            result['result_code'] = 'instance_incarnation_changed'
    result['finished_at'] = now()
    return result


def _set_remote_instance_url_legacy(remote: dict, target_path: str,
                            instance_name: str, url: str) -> None:
    """Update and read back options on the exact ensured project instance."""
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,30}", instance_name or ""):
        raise ValueError("invalid remote Sandbox instance name")
    rows = list_remote_instances(remote, target_path)
    matches = [row for row in rows if isinstance(row, dict)
               and row.get("name") == instance_name]
    if len(matches) != 1:
        raise RuntimeError("remote URL target is not uniquely registered to this project")
    sb = remote_sb_path(remote)
    wp = shlex.join([sb, "--instance", instance_name, "wp", "--local",
                     "--project-dir", target_path])
    # Clear ambient label routing as well as explicitly selecting the instance.
    # Readback uses the same selector; a partial write never reports completion.
    cmd = (
        f"unset SANDBOX_INSTANCE SANDBOX_LABEL; cd {shlex.quote(target_path)} && "
        f"{wp} option update home {shlex.quote(url)} && "
        f"{wp} option update siteurl {shlex.quote(url)} && "
        f"test \"$({wp} option get home)\" = {shlex.quote(url)} && "
        f"test \"$({wp} option get siteurl)\" = {shlex.quote(url)}"
    )
    res = ssh_run(remote, cmd, timeout=120)
    if res.returncode != 0:
        raise RuntimeError(
            f"remote_instance_url_incomplete: inspect the exact target before retrying: "
            f"{_safe_remote_diagnostic(res, remote, limit=1000)}"
        )


# Transports check the source with require_git_checkout before calling a
# deploy that carries this marker, so a non-git source fails before any
# remote admission probe or deploy-repo creation.
deploy_exact_working_tree.requires_git_checkout = True


def current_branch(project_root, *, allow_detached: bool = False) -> str | None:
    """The local project's current git branch name. Raises on a detached
    HEAD -- deploy needs a named branch to push to."""
    try:
        res = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=str(project_root), env=git_environment(), capture_output=True, text=True, check=False,
        )
    except (FileNotFoundError, NotADirectoryError):
        res = None
    branch = (res.stdout or "").strip() if res is not None else ""
    if res is None or res.returncode != 0 or not branch:
        raise SourceNotGitCheckout(project_root)
    if branch == "HEAD":
        if allow_detached:
            return None
        raise RuntimeError(
            "could not determine the current git branch (detached HEAD?) -- "
            "deploy needs a named branch checked out"
        )
    return branch


def _source_tree_commit(project_root, source_root, commit: str) -> tuple[str, Path]:
    """Create the committed tree containing only ``source_root``.

    A Git commit made in an outer checkout always carries the outer tree.  A
    nested hosting manifest must instead push a deterministic subtree commit,
    while the dirty overlay remains relative to the same source root.  Git's
    subtree splitter preserves the source-root history, so a normal mutable
    branch remains fast-forwardable and an immutable source-ref maps to a
    stable SHA-derived artifact without force-pushing.
    """
    source = Path(source_root).resolve()
    result = subprocess.run(
        ["git", "-C", str(source), "rev-parse", "--show-toplevel"],
        env=git_environment(overrides={"GIT_NO_LAZY_FETCH": "1", "GIT_NO_REPLACE_OBJECTS": "1"}), capture_output=True, text=True, check=False, timeout=120,
    )
    checkout = (result.stdout or "").strip()
    if result.returncode != 0 or not checkout:
        raise RuntimeError("could not determine the Git checkout for source_root")
    checkout_path = Path(checkout).resolve()
    try:
        relative = source.relative_to(checkout_path)
    except ValueError as exc:
        raise ValueError("source_root must stay within the Git checkout") from exc
    if not relative.parts:
        return commit, checkout_path
    prefix = PurePosixPath(*relative.parts).as_posix()
    split = subprocess.run(
        ["git", "subtree", "split", f"--prefix={prefix}", commit],
        cwd=str(checkout_path), env=git_environment(overrides={"GIT_NO_LAZY_FETCH": "1", "GIT_NO_REPLACE_OBJECTS": "1"}), capture_output=True, text=True, check=False, timeout=120,
    )
    split_sha = next(
        (line.strip().lower() for line in reversed((split.stdout or "").splitlines())
         if re.fullmatch(r"[0-9a-fA-F]{40}", line.strip())),
        None,
    )
    if split.returncode != 0 or split_sha is None:
        detail = _safe_remote_diagnostic(split, limit=500)
        raise RuntimeError(f"could not create source-root commit: {detail}")
    return split_sha, checkout_path


_PUSH_PROGRESS_FIRST_SECONDS = 15
_PUSH_LOG_TAIL_BYTES = 64 * 1024
_PUSH_METER_LINE = re.compile(
    r"^(?:remote: )?(?:(?:Enumerating|Counting|Compressing|Writing) objects|Resolving deltas"
    r"|Unpacking objects):|^Delta compression using |^Total \d+ \(delta ")
_PUSH_SENT = re.compile(
    r"Writing objects:\s+(\d{1,3})% \(\d+/\d+\)(?:, ([\d.]+ (?:bytes|[KMGT]iB)))?")


class _PushExpired(Exception):
    def __init__(self, sent: str | None) -> None:
        self.sent = sent
        super().__init__("push expired")


def _push_sent(log: str) -> str | None:
    """How far Git's own meter says the upload is, for example ``45% of the objects, 3.21 MiB``."""
    found = _PUSH_SENT.findall(log)
    if not found:
        return None
    percent, size = found[-1]
    return f"{percent}% of the objects" + (f", {size}" if size else "")


def _push_progress_to_stderr(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def _run_metered_push(argv: list[str], *, cwd: str, env: dict, timeout: int, limit: int,
                      progress=None) -> subprocess.CompletedProcess:
    """Run one push. Report it after 15 s and then at doubling intervals.

    Git's meter goes to a private file, so its output is never streamed. The
    returned ``stderr`` holds only what is not the meter. The child stays in
    this process group: cancelling the job that owns the push ends it too.
    """
    emit = progress or _push_progress_to_stderr
    started = time.monotonic()
    done = threading.Event()
    with tempfile.TemporaryFile() as log:
        def read() -> str:
            # ``pread`` leaves the offset, which the child shares, alone.
            size = os.fstat(log.fileno()).st_size
            offset = max(0, size - _PUSH_LOG_TAIL_BYTES)
            return os.pread(log.fileno(), _PUSH_LOG_TAIL_BYTES, offset).decode("utf-8", "replace")

        def report() -> None:
            pause = _PUSH_PROGRESS_FIRST_SECONDS
            while not done.wait(pause):
                elapsed = time.monotonic() - started
                pause = max(pause, elapsed)
                try:
                    emit(f"[Sandbox] source push: {_push_sent(read()) or 'preparing the objects'}"
                         f" after {elapsed:.0f}s (this try may take {timeout}s, limit {limit}s)")
                except (OSError, ValueError):
                    return  # A closed stream never fails the push.

        reporter = threading.Thread(target=report, name="source-push-progress", daemon=True)
        reporter.start()
        try:
            result = subprocess.run(argv, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=log,
                                    text=True, timeout=timeout, check=False)
        except subprocess.TimeoutExpired:
            raise _PushExpired(_push_sent(read())) from None
        finally:
            done.set()
            reporter.join()
        if result.stderr is None:
            result.stderr = "\n".join(
                line for line in re.split(r"[\r\n]+", read())
                if line.strip() and not _PUSH_METER_LINE.match(line))
        return result


def push_commits(
    remote: dict,
    project_root,
    target_path: str,
    branch: str | None,
    *,
    source_ref: str | None = None,
    resolved_sha: str | None = None,
    source_root: str | Path | None = None,
    push_timeout: int | None = None,
    allow_detached: bool = False,
    fallback_to_sha_ref: bool = False,
    pinned_commit: str | None = None,
    destination: str | None = None,
    progress=None,
) -> str:
    """Push the committed source artifact to the deploy-target repo.

    ``progress`` receives a few lines during a long push; without it they go
    to stderr, so ``--json`` output on stdout stays one object.

    ``pinned_commit`` names the exact local commit object to push. It must
    exist locally; it is pushed as ``<sha>:refs/heads/sandbox-source-<sha>``
    and ``HEAD`` and ``branch`` are never read, so a checkout that moves
    during the push cannot change what is published. ``destination`` names
    another ref for it, one that belongs to a single job start.

    ``allow_detached`` lets a call without a branch push the immutable
    ``sandbox-source-<sha>`` ref. ``fallback_to_sha_ref`` is separate: it lets
    a named-branch push that stays locked by concurrent pushes publish that
    ref instead. Only a caller that needs the exact tree, not the branch,
    passes it; a strict named-branch deploy never becomes a SHA-ref push, and
    a permanent refusal such as a branch namespace collision never falls back.

    A normal project resolves ``HEAD`` once and pushes that literal commit.
    When ``source_root`` is a
    nested checkout path, Git subtree creates a commit whose root is exactly
    that directory before the push; dirty files are applied separately by the
    caller.  Both paths use the same registered SSH transport and never route
    through another Git remote.
    """
    push_timeout = normalize_remote_push_timeout(
        REMOTE_PUSH_TIMEOUT_DEFAULT_SECONDS if push_timeout is None else push_timeout
    )
    push_url = git_ssh_url(remote, target_path)
    source_commit = resolved_sha
    push_cwd = Path(project_root)
    if pinned_commit is not None:
        if source_ref is not None or (resolved_sha is not None and resolved_sha != pinned_commit):
            raise ValueError("a pinned commit cannot be combined with another source")
        if not isinstance(pinned_commit, str) or not re.fullmatch(r"[0-9a-f]{40}", pinned_commit):
            raise ValueError("pinned commit must be a full lowercase commit id")
        present = subprocess.run(
            ["git", "cat-file", "-e", f"{pinned_commit}^{{commit}}"],
            cwd=str(project_root), env=git_environment(), capture_output=True, text=True,
            check=False, timeout=30,
        )
        if present.returncode != 0:
            raise RuntimeError("the pinned source commit is not present in the local repository")
        source_commit = pinned_commit
        # The immutable SHA ref, never the mutable branch HEAD points at.
        branch = None
        allow_detached = True
        fallback_to_sha_ref = False
    elif source_ref is not None:
        source_commit = resolved_sha or resolve_source_ref(project_root, source_ref)
    elif source_commit is None:
        head_res = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(project_root), env=git_environment(), capture_output=True, text=True, check=False,
        )
        source_commit = (head_res.stdout or "").strip().lower()
        if head_res.returncode != 0:
            raise RuntimeError("could not resolve the committed source tree")
    if not isinstance(source_commit, str) or not re.fullmatch(r"[0-9a-f]{40}", source_commit):
        raise ValueError("deployment source did not resolve to a full lowercase commit")
    if source_ref is not None:
        # A SHA-derived ref is immutable by construction: repeated deploys
        # address the same object and never move a user-named branch.
        destination = f"refs/heads/sandbox-source-{source_commit}"
        source_spec = f"{source_commit}:{destination}"
    else:
        if not isinstance(branch, str) or not branch.strip():
            if not allow_detached:
                raise ValueError("deploy branch is required for a working-tree source")
            destination = destination or f"refs/heads/sandbox-source-{source_commit}"
            source_spec = f"{source_commit}:{destination}"
        else:
            source_spec = f"{source_commit}:refs/heads/{branch}"
    if source_root is not None:
        tree_commit, push_cwd = _source_tree_commit(project_root, source_root, source_commit or "")
        # A subtree commit cannot update a branch previously seeded with the
        # full outer checkout: Git correctly rejects that non-fast-forward
        # update, and force-pushing would destroy an existing deploy history.
        # Every nested source therefore gets its own immutable tree-SHA ref,
        # regardless of whether the caller selected a mutable branch or an
        # immutable source_ref.  The checked-out target is reset to the
        # returned subtree SHA below.
        destination = f"refs/heads/sandbox-source-{tree_commit}"
        source_spec = f"{tree_commit}:{destination}"
    deadline = time.monotonic() + push_timeout

    def push(spec: str):
        # Retry only a ref-lock race, with jittered exponential backoff, inside
        # the one push budget. Auth, permission and transport errors return
        # on the first attempt.
        for attempt in range(_PUSH_REF_LOCK_ATTEMPTS):
            try:
                with _ssh_session(remote, deadline=deadline) as session:
                    # Read here, because opening the connection takes time too.
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise RemotePushTimeout(push_timeout)
                    env = git_environment(overrides={"GIT_SSH_COMMAND": git_ssh_command(remote, **session)})
                    result = _run_metered_push(
                        ["git", "push", "--progress",
                         "--receive-pack=git -c receive.denyCurrentBranch=ignore receive-pack",
                         push_url, spec],
                        cwd=str(push_cwd), env=env, timeout=max(1, math.ceil(remaining)),
                        limit=push_timeout, progress=progress)
            except _PushExpired as exc:
                raise RemotePushTimeout(push_timeout, sent=exc.sent) from None
            if not _is_ref_lock_contention(result) or attempt + 1 >= _PUSH_REF_LOCK_ATTEMPTS:
                return result
            delay = min(_PUSH_REF_LOCK_MAX_DELAY, _PUSH_REF_LOCK_BASE_DELAY * (2 ** attempt))
            delay *= random.uniform(0.5, 1.0)
            if deadline - time.monotonic() <= delay:
                return result
            time.sleep(delay)
        return result

    res = push(source_spec)
    if (_is_ref_lock_contention(res) and fallback_to_sha_ref is True
            and source_root is None and source_ref is None
            and isinstance(branch, str) and branch.strip()):
        # The named branch stayed locked by other pushes. A caller that
        # accepts the exact tree instead takes the immutable SHA ref, which
        # every submission of this commit shares without moving the branch.
        res = push(f"{source_commit}:refs/heads/sandbox-source-{source_commit}")
    if res.returncode != 0:
        if _is_remote_branch_diverged(res):
            raise RemoteBranchDiverged()
        raise RemotePushFailed(
            f"git push to remote failed: "
            f"{_safe_remote_diagnostic(res, remote, limit=1000)}"
            "; check the server with `sb remote readiness NAME`, then retry"
        )
    if source_root is not None:
        return tree_commit
    return source_commit


def _materialization_pending_file() -> Path:
    return RUNTIME_DIR / "remote-materialization" / "pending.json"


def _materialization_key(remote) -> str | None:
    name = remote.get("_remote_name") if isinstance(remote, dict) else None
    return name if isinstance(name, str) and re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", name) else None


@contextmanager
def _materialization_pending():
    """Read-modify-write of the controller's record of unknown-completion operations."""
    import fcntl
    path = _materialization_pending_file()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(path.with_name("pending.lock"), "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            value = json.loads(path.read_text())
        except (OSError, ValueError):
            value = {}
        if not isinstance(value, dict):
            value = {}
        before = json.dumps(value, sort_keys=True)
        yield value
        if json.dumps(value, sort_keys=True) != before:
            temporary = path.with_name(f".pending.{os.getpid()}")
            temporary.write_text(json.dumps(value, sort_keys=True, indent=2) + "\n")
            os.chmod(temporary, 0o600)
            os.replace(temporary, path)


def recorded_materialization_operations(remote) -> dict:
    """{target_path: operation_id} this controller left with unknown completion."""
    key = _materialization_key(remote)
    if key is None:
        return {}
    try:
        with _materialization_pending() as pending:
            rows = pending.get(key) if isinstance(pending.get(key), dict) else {}
            return {path: op for path, op in rows.items()
                    if isinstance(path, str) and isinstance(op, str) and re.fullmatch(r"[0-9a-f]{32}", op)}
    except OSError:
        return {}  # evidence only, like _record/_forget


def _record_materialization(remote, target_path: str, operation_id: str | None) -> None:
    """Remember (or, with None, forget) an operation whose completion is unknown."""
    key = _materialization_key(remote)
    if key is None:
        return
    try:
        with _materialization_pending() as pending:
            rows = pending.setdefault(key, {})
            if not isinstance(rows, dict):
                rows = pending[key] = {}
            if operation_id is None:
                rows.pop(target_path, None)
            else:
                rows[target_path] = operation_id
            if not rows:
                pending.pop(key, None)
    except OSError:
        pass  # evidence only; the remote lock itself is unchanged


def _forget_materialization(remote, target_path: str, operation_id: str) -> None:
    """Drop the record only while it still names ``operation_id`` (one lock).

    Another process may have recorded a newer lost operation for the same path
    after this one was released; that record must survive.
    """
    key = _materialization_key(remote)
    if key is None:
        return
    try:
        with _materialization_pending() as pending:
            rows = pending.get(key)
            if isinstance(rows, dict) and rows.get(target_path) == operation_id:
                rows.pop(target_path)
                if not rows:
                    pending.pop(key, None)
    except OSError:
        pass


def _reconcile_recorded_materialization(remote, target_path: str) -> str | None:
    """Release this controller's own recorded operation when its receipt is idle/complete.

    Returns the operation id it released, else None (busy stays busy). The
    coordinator's receipt is the only cessation proof; an original coordinator
    still running holds its flock, so inspect cannot read it and nothing is released.
    """
    from sandbox.core.remote_materialization import (
        RemoteMaterializationLease, RemoteMaterializationUnknown)
    operation_id = recorded_materialization_operations(remote).get(target_path)
    if operation_id is None:
        return None
    try:
        evidence = RemoteMaterializationLease(remote, target_path, ssh_run,
                                              operation_id=operation_id).inspect()
        if evidence.get("state") not in ("idle", "complete"):
            return None
        RemoteMaterializationLease(remote, target_path, ssh_run,
                                   operation_id=operation_id).reconcile()
    except RemoteMaterializationUnknown:
        return None
    _forget_materialization(remote, target_path, operation_id)
    return operation_id


# Exit 0: the lock in argv[1] is gone, its holder has the flock, or it wrote in the last 30 s.
_LIVE_HOLDER = r"""
import os, stat, sys, time
try:
    lock = os.lstat(sys.argv[1])
except FileNotFoundError:
    sys.exit(0)
if not stat.S_ISDIR(lock.st_mode):
    sys.exit(1)
written = [lock.st_mtime]
for entry in os.scandir(sys.argv[1]):
    info = entry.stat(follow_symlinks=False)
    written.append(info.st_mtime)
    if entry.name == "control" and stat.S_ISREG(info.st_mode):
        held = "%02x:%02x:%d" % (os.major(info.st_dev), os.minor(info.st_dev), info.st_ino)
        with open("/proc/locks") as table:
            if any(row.split()[1:2] == ["FLOCK"] and held in row.split() for row in table):
                sys.exit(0)
sys.exit(0 if -5 < time.time() - max(written) < 30 else 1)
"""


def _materialization_holder_is_live(remote, target_path: str) -> bool:
    """Whether the lock's holder runs a step now, wrote something in the last 30 s or is done.

    Reads only: taking the flock, even for a moment, would fail the holder's next step.
    Anything unclear is not live, and the refusal then says only what is known.
    """
    from sandbox.workspaces.checkout import materialization_lock_name

    lock = posixpath.join(posixpath.dirname(target_path.rstrip("/")), materialization_lock_name(target_path))
    try:
        return ssh_run(remote, shlex.join(["python3", "-I", "-c", _LIVE_HOLDER, lock]), timeout=15).returncode == 0
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return False


@contextmanager
def _remote_materialization_lock(remote: dict, target_path: str):
    """Retain physical exclusion whenever remote cessation is unproven."""
    from sandbox.core.remote_materialization import (
        RemoteMaterializationBusy, RemoteMaterializationLease, RemoteMaterializationUnknown)

    lease = RemoteMaterializationLease(remote, target_path, ssh_run)
    try:
        try:
            lease.acquire()
        except RemoteMaterializationBusy as busy:
            # A sync this controller lost (timeout) left a completed receipt:
            # release that exact operation once, then take the lock.
            if _reconcile_recorded_materialization(remote, target_path) is None:
                pending = recorded_materialization_operations(remote).get(target_path)
                holder = pending or busy.operation_id
                name = _materialization_key(remote) or "REMOTE"
                live = pending is None and _materialization_holder_is_live(remote, target_path)
                refusal = RemoteMaterializationBusy(
                    "remote source materialization lock is busy"
                    + (f" (operation {pending} of an earlier sync is still unsettled)" if pending
                       else f" (held by operation {holder})" if holder else "")
                    + f"; inspect with `sb remote materialization inspect {name}"
                    + (f" --operation-id {holder}" if holder else " --operation-id OPERATION_ID")
                    + " --project-dir DIR`"
                    + (". Another start of this project is copying its source right now; "
                       "start this one again in about 15 seconds." if live else ""),
                    operation_id=holder)
                refusal.live = live
                raise refusal from None
            # Bind the new lease before acquiring, so a lost response records
            # this operation, not the one just released.
            lease = RemoteMaterializationLease(remote, target_path, ssh_run)
            lease.acquire()
    except RemoteMaterializationUnknown:
        _record_materialization(remote, target_path, lease.operation_id)
        raise
    # Holding the lock proves any operation recorded for this path is released
    # (elsewhere, by hand): drop that stale record, never a newer one.
    stale = recorded_materialization_operations(remote).get(target_path)
    if stale is not None and stale != lease.operation_id:
        _forget_materialization(remote, target_path, stale)
    try:
        yield lease
    finally:
        # Local exceptions before dispatch and positively completed remote
        # failures can release. Transport loss never sends an unlock command.
        if not lease.unknown:
            try:
                lease.release()
            except RemoteMaterializationUnknown:
                _record_materialization(remote, target_path, lease.operation_id)
                raise
        else:
            _record_materialization(remote, target_path, lease.operation_id)


def inspect_remote_materialization(remote, target_path: str, operation_id: str):
    """Read one original lease receipt without replay or source mutation."""
    from sandbox.core.remote_materialization import RemoteMaterializationLease
    return RemoteMaterializationLease(
        remote, target_path, ssh_run, operation_id=operation_id,
    ).inspect()


def reconcile_remote_materialization(remote, target_path: str, operation_id: str):
    """Explicitly release a positively completed original operation only."""
    from sandbox.core.remote_materialization import RemoteMaterializationLease
    result = RemoteMaterializationLease(
        remote, target_path, ssh_run, operation_id=operation_id,
    ).reconcile()
    _forget_materialization(remote, target_path, operation_id)
    return result


def _full_disk_note(remote, target_path: str) -> str:
    """ "; the disk ... is full" when a failed source step left no free space, else "".

    The step's own output is not kept, so ask the server once, after the failure.
    """
    parent = posixpath.dirname(target_path.rstrip("/"))
    try:
        probe = ssh_run(remote, f"df -Pk -- {shlex.quote(parent)}", timeout=10)
        free_kib = int((probe.stdout or "").splitlines()[-1].split()[3])
    except (OSError, subprocess.SubprocessError, RuntimeError, ValueError, IndexError,
            AttributeError, TypeError):
        return ""
    if getattr(probe, "returncode", 1) != 0 or free_kib >= 10 * 1024:
        return ""
    return (f"; the disk of the remote server is full ({free_kib // 1024} MB free at {parent}): "
            "free some space, then try again")


def _reset_target_to_unlocked(remote: dict, target_path: str, sha: str, *, lease) -> None:
    """Reset the VPS working tree to the just-pushed commit BEFORE applying
    the uncommitted layer -- this is what makes each deploy REPLACE rather
    than stack (spec FR-007): any diff a previous deploy applied is wiped
    here, never left silently underneath a new one.

    `git reset --hard` alone only rewinds TRACKED files -- it does nothing
    about untracked files a previous deploy transferred (apply_uncommitted's
    untracked-file step). Without also removing those, a file added by
    deploy #1 and later deleted locally would survive on the VPS forever,
    breaking the "replace, not stack" guarantee for exactly that class of
    file. `git clean -fd` (no `-x`) removes untracked-but-not-ignored files
    only -- gitignored build output (node_modules/vendor/etc) is never
    touched, since those were never part of the deploy in the first place."""
    reset = (
        f"cd {shlex.quote(target_path)} && "
        # Keep the worktree's HEAD independent of refs updated by concurrent
        # receive-pack. Only this leased publisher changes its checkout HEAD.
        f"git update-ref --no-deref HEAD {shlex.quote(sha)} && "
        f"git reset --hard {shlex.quote(sha)} && git clean -fd"
    )
    # Bound the stateful reset on the VPS as well as in the local SSH client.
    # The coordinator separately waits for all descendants. GNU timeout alone
    # is not cessation proof; a lost client retains the original exclusion.
    cmd = (
        "exec timeout --signal=TERM "
        f"--kill-after={REMOTE_RESET_KILL_GRACE_SECONDS}s "
        f"{REMOTE_RESET_TIMEOUT_SECONDS}s sh -c {shlex.quote(reset)}"
    )
    res = lease.run(cmd, timeout=REMOTE_RESET_CLIENT_TIMEOUT_SECONDS)
    if res.returncode == 124:
        raise RuntimeError(
            f"remote reset timed out after {REMOTE_RESET_TIMEOUT_SECONDS}s"
        )
    if res.returncode != 0:
        raise RuntimeError(
            f"could not reset the VPS working tree to {sha}: "
            f"{_safe_remote_diagnostic(res, remote, limit=500)}"
            + _full_disk_note(remote, target_path)
        )


def reset_target_to(remote: dict, target_path: str, sha: str) -> None:
    with _remote_materialization_lock(remote, target_path) as lease:
        _reset_target_to_unlocked(remote, target_path, sha, lease=lease)


def capture_uncommitted(project_root) -> tuple[str, list[str]]:
    """Returns (tracked_diff_text, untracked_file_relpaths). Plain `git diff`
    alone misses brand-new untracked files entirely -- captured via a
    separate `git status --porcelain` pass, filtered to `??` entries (already
    .gitignore-aware, since that's exactly what `git status` itself respects,
    so build-artifact trees like node_modules/vendor are never included).

    Uses `--untracked-files=all`: plain `git status --porcelain` COLLAPSES a
    brand-new untracked DIRECTORY to just its directory name (e.g. `subdir/`)
    rather than listing the files inside it -- a real bug caught only by
    live-verifying against an actual remote (a mocked porcelain string in a
    unit test can't reveal this, since the mock has to assume the shape it's
    testing). Without `=all`, a new file inside a new untracked directory
    would be silently skipped entirely by apply_uncommitted's
    `local_path.is_file()` check (a directory is never a file)."""
    # `--relative` is essential for a source root nested below the Git
    # checkout.  Without it Git emits paths such as `site/compose.yml` while
    # callers treat `project_root` (the site directory) as the transfer root,
    # causing a second `site/` prefix on the remote and silently missing files
    # when the target is expected to be the declared source root.
    diff_res = subprocess.run(
        ["git", "diff", "--relative", "HEAD"],
        cwd=str(project_root), env=git_environment(), capture_output=True, text=True, check=False,
    )
    diff_text = diff_res.stdout or ""
    status_res = subprocess.run(
        ["git", "status", "--short", "--untracked-files=all"],
        cwd=str(project_root), env=git_environment(), capture_output=True, text=True, check=False,
    )
    untracked = []
    status_entries = []
    tracked_changes = False
    skipped = 0
    for line in (status_res.stdout or "").splitlines():
        if len(line) < 3:
            continue
        status_entries.append(line)
        relative = line[3:].strip()
        status = line[:2]
        # `git status --short` can still report untracked siblings as
        # `../name` when the declared source root is nested in the checkout.
        # They are outside the transfer root and must not be copied (nor later
        # rejected as unsafe paths by apply_uncommitted).
        path = Path(relative)
        if path.is_absolute() or ".." in path.parts:
            continue
        if status == "??":
            if is_appledouble_basename(relative):
                skipped += 1
                continue
            untracked.append(relative)
        elif status.strip():
            # A sidecar-only tracked edit must not make the overlay appear
            # dirty.  This status pass is already part of the capture, so no
            # extra Git invocation (or diff content parsing) is needed.
            if is_appledouble_basename(relative):
                skipped += 1
            else:
                tracked_changes = True
    if diff_text.strip() and status_entries and not tracked_changes:
        diff_text = ""
    emit_appledouble_skip_diagnostic(skipped, context="dirty-overlay")
    return diff_text, untracked


DEPLOY_SNAPSHOT_MAX_FILES = 10_000
DEPLOY_SNAPSHOT_MAX_BYTES = 512 * 1024 * 1024


def dirty_overlay_entries(project_root, diff_text: str, untracked: list[str],
                          include_paths: list[str] | None = None, *,
                          max_files: int = DEPLOY_SNAPSHOT_MAX_FILES) -> tuple[set[str], set[str]]:
    """Name what a dirty overlay carries: ``(files, deleted)``.

    The deployer's own collection and file limit, shared with admission
    checks that must agree with it (``sb exec --remote``). Each file is then
    checked by :func:`overlay_member`, in sorted order with the byte limit,
    exactly as the archive is built.
    """
    root = Path(project_root).resolve()
    names = set(untracked)
    deleted: set[str] = set()
    if diff_text.strip():
        changed = subprocess.run(
            ["git", "diff", "--name-only", "--relative", "HEAD"],
            cwd=str(root), env=git_environment(), capture_output=True,
            text=True, check=False,
        )
        if changed.returncode != 0:
            raise RuntimeError("could not identify changed deployment source files")
        names.update(line.strip() for line in (changed.stdout or "").splitlines()
                     if line.strip())
        removed = subprocess.run(
            ["git", "diff", "--name-only", "--relative", "--diff-filter=D", "HEAD"],
            cwd=str(root), env=git_environment(), capture_output=True,
            text=True, check=False,
        )
        if removed.returncode != 0:
            raise RuntimeError("could not identify deleted deployment source files")
        deleted.update(line.strip() for line in (removed.stdout or "").splitlines()
                       if line.strip())
    names.update(validate_deploy_include_paths(root, include_paths or []))
    filtered_names, skipped_names = filter_appledouble_paths(sorted(names))
    filtered_deleted, skipped_deleted = filter_appledouble_paths(sorted(deleted))
    emit_appledouble_skip_diagnostic(
        skipped_names + skipped_deleted, context="dirty-overlay",
    )
    names = set(filtered_names)
    deleted = set(filtered_deleted)
    names.difference_update(deleted)
    if len(names) + len(deleted) > max_files:
        raise DirtyOverlayRefused(f"exceeds the file limit ({len(names) + len(deleted)} files, limit {max_files})")
    for relative in deleted:
        path = Path(relative)
        if path.is_absolute() or ".." in path.parts or "\x00" in relative:
            raise DirtyOverlayRefused("contains an unsafe path", relative)
    return names, deleted


def overlay_member(root, relative: str):
    """The local file one overlay entry carries, None if it no longer exists.

    Only safe relative paths and regular files; a symbolic link is refused.
    """
    path = Path(relative)
    if path.is_absolute() or ".." in path.parts or "\x00" in relative:
        raise DirtyOverlayRefused("contains an unsafe path", relative)
    local = Path(root) / path
    if local.is_symlink():
        raise DirtyOverlayRefused("does not accept symbolic links", relative)
    if not local.exists():
        return None
    if not local.is_file():
        raise DirtyOverlayRefused("accepts regular files only", relative)
    return local


def snapshot_dirty_overlay(project_root, diff_text: str, untracked: list[str],
                           include_paths: list[str] | None = None, *,
                           max_files: int = DEPLOY_SNAPSHOT_MAX_FILES,
                           max_bytes: int = DEPLOY_SNAPSHOT_MAX_BYTES) -> dict:
    """Build one immutable bounded artifact and identity for an overlay."""
    root = Path(project_root).resolve()
    names, deleted = dirty_overlay_entries(root, diff_text, untracked, include_paths,
                                           max_files=max_files)
    total = 0
    archive_buffer = io.BytesIO()
    files = 0
    with tarfile.open(fileobj=archive_buffer, mode="w") as archive:
        for relative in sorted(names):
            local = overlay_member(root, relative)
            if local is None:
                continue
            content = bytearray()
            with local.open("rb") as stream:
                while True:
                    chunk = stream.read(64 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > max_bytes:
                        raise DirtyOverlayRefused(f"exceeds the byte limit ({max_bytes} bytes)", relative)
                    content.extend(chunk)
            info = tarfile.TarInfo(relative)
            info.size = len(content)
            info.mode = local.stat().st_mode & 0o777
            info.mtime = 0
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            archive.addfile(info, io.BytesIO(content))
            files += 1
    archive_bytes = archive_buffer.getvalue() if files else b""
    from sandbox.services.source_fingerprint import dirty_overlay_fingerprint
    value = dirty_overlay_fingerprint(deleted, archive_bytes)
    return {"identity": f"sha256:{value}", "digest": value,
            "archive": archive_bytes, "deleted": sorted(deleted), "files": files}


def dirty_overlay_identity(project_root, diff_text: str,
                           untracked: list[str]) -> str:
    """Compatibility wrapper for callers that need only the artifact identity."""
    return snapshot_dirty_overlay(project_root, diff_text, untracked)["identity"]


def deploy_project_descriptor_files(project_root) -> list[str]:
    """Return project-local runtime descriptors that deploy must carry.

    A repository may intentionally keep ``sandbox.config.*`` out of Git (for
    example through ``.git/info/exclude``). The descriptor is still required
    to reconstruct plugin mounts on the remote. Transfer only the selected
    primary project descriptor; machine overrides and secret files remain
    local by design.
    """
    from sandbox.config.descriptors import primary_config

    root = Path(project_root).expanduser().resolve()
    selected = primary_config(root)
    if selected is None:
        selected = next(
            (root / name for name in (".wp-env.json",)
             if (root / name).is_file()),
            None,
        )
    if selected is None:
        return []
    try:
        relative = selected.relative_to(root)
    except ValueError as exc:
        raise RuntimeError("project descriptor must stay within the deploy root") from exc
    if not selected.is_file():
        raise RuntimeError("project descriptor is not a regular file")
    if is_appledouble_basename(relative):
        emit_appledouble_skip_diagnostic(1, context="dirty-overlay")
        return []
    return [relative.as_posix()]


_DEPLOY_INCLUDE_SECRET_NAMES = {
    ".env", ".env.local", ".env.production", ".env.development",
    "id_rsa", "id_ed25519", "credentials.json", "auth.json",
}
_DEPLOY_INCLUDE_SECRET_SUFFIXES = (".pem", ".key", ".p12", ".pfx")
_DEPLOY_INCLUDE_MAX_FILES = 10_000
_DEPLOY_INCLUDE_MAX_BYTES = 512 * 1024 * 1024


def validate_deploy_include_paths(project_root, paths) -> list[str]:
    """Validate explicit ignored build artifacts before remote transfer."""
    if paths is None:
        return []
    if not isinstance(paths, (list, tuple)):
        raise ValueError("deploy include paths must be repeatable relative paths")
    root = Path(project_root).expanduser().resolve()
    selected: list[str] = []
    seen: set[str] = set()
    files = 0
    total_bytes = 0
    for raw in paths:
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError("deploy include paths must be non-empty relative paths")
        relative = Path(raw).expanduser()
        if relative.is_absolute() or ".." in relative.parts:
            raise ValueError(f"unsafe deploy include path: {raw!r}")
        if any(
            part in _DEPLOY_INCLUDE_SECRET_NAMES
            or part.startswith(".env.")
            or part.endswith(_DEPLOY_INCLUDE_SECRET_SUFFIXES)
            or part in {".git", ".sandbox"}
            for part in relative.parts
        ):
            raise ValueError(f"deploy include path looks sensitive or machine-local: {raw!r}")
        path = (root / relative).resolve()
        try:
            path.relative_to(root)
        except ValueError as exc:
            raise ValueError(f"deploy include path escapes the project root: {raw!r}") from exc
        if path.is_symlink():
            raise ValueError(f"deploy include path must not be a symbolic link: {raw!r}")
        if not path.exists():
            raise ValueError(f"deploy include path does not exist: {raw!r}")
        candidates = [path] if path.is_file() else [
            child for child in path.rglob("*")
            if child.is_file() and not child.is_symlink()
        ] if path.is_dir() else []
        for child in candidates:
            child_relative = child.relative_to(root).as_posix()
            if is_appledouble_basename(child_relative) or child_relative in seen:
                continue
            if any(
                part in _DEPLOY_INCLUDE_SECRET_NAMES
                or part.startswith(".env.")
                or part.endswith(_DEPLOY_INCLUDE_SECRET_SUFFIXES)
                or part in {".git", ".sandbox"}
                for part in Path(child_relative).parts
            ):
                raise ValueError(f"deploy include path contains a sensitive file: {child_relative!r}")
            size = child.stat().st_size
            files += 1
            total_bytes += size
            if files > _DEPLOY_INCLUDE_MAX_FILES:
                raise ValueError(
                    f"deploy include paths exceed the {_DEPLOY_INCLUDE_MAX_FILES}-file limit"
                )
            if total_bytes > _DEPLOY_INCLUDE_MAX_BYTES:
                raise ValueError(
                    "deploy include paths exceed the 512 MiB transfer limit"
                )
            seen.add(child_relative)
            selected.append(child_relative)
    return selected


def _apply_uncommitted_unlocked(remote: dict, target_path: str, project_root,
                       diff_text: str, untracked: list[str],
                       include_paths: list[str] | None = None,
                       overlay_snapshot: dict | None = None, *, lease) -> int:
    """Apply one immutable overlay artifact, never rereading source bytes."""
    snapshot = overlay_snapshot or snapshot_dirty_overlay(
        project_root, diff_text, untracked, include_paths,
    )
    applied = 0
    deleted = snapshot.get("deleted") or []
    if deleted:
        # Paths travel on stdin, NUL-separated: one argv string is capped at
        # 128 KiB on Linux, about a thousand deletions. Each path is absolute
        # under the target (no option injection) and holds no NUL or "..".
        for relpath in deleted:
            parts = PurePosixPath(relpath)
            if not relpath or "\0" in relpath or parts.is_absolute() or ".." in parts.parts:
                raise DirtyOverlayRefused("contains an unsafe path", relpath)
        paths = "\0".join(target_path.rstrip('/') + '/' + relpath for relpath in deleted)
        rm_res = lease.run("xargs -0 rm -f --", timeout=30,
                           input_data=paths.encode("utf-8", "surrogateescape"))
        if rm_res.returncode != 0:
            raise RuntimeError(
                "could not remove deleted files on remote: "
                f"{_safe_remote_diagnostic(rm_res, remote, limit=500)}"
            )
        applied += len(deleted)
    archive = snapshot.get("archive") or b""
    if archive:
        extract = (
            f"mkdir -p -- {shlex.quote(target_path)} && "
            f"tar -xf - -C {shlex.quote(target_path)}"
        )
        extract = "exec timeout --signal=TERM --kill-after=15s 90s sh -c " + shlex.quote(extract)
        copy_res = lease.run(extract, timeout=120, input_data=archive)
        if copy_res.returncode != 0:
            raise RuntimeError(
                "could not transfer dirty files: "
                f"{_safe_remote_diagnostic(copy_res, remote, limit=500)}"
                + _full_disk_note(remote, target_path)
            )
        applied += int(snapshot.get("files") or 0)
    return applied


def apply_uncommitted(remote: dict, target_path: str, project_root,
                      diff_text: str, untracked: list[str],
                      include_paths: list[str] | None = None,
                      overlay_snapshot: dict | None = None) -> int:
    with _remote_materialization_lock(remote, target_path) as lease:
        return _apply_uncommitted_unlocked(
            remote, target_path, project_root, diff_text, untracked,
            include_paths, overlay_snapshot, lease=lease,
        )


def update_target_to(remote: dict, target_path: str, sha: str, *,
                     project_root=None, diff_text: str = "",
                     untracked: list[str] | None = None,
                     include_paths: list[str] | None = None,
                     overlay_snapshot: dict | None = None,
                     content_receipt: dict | None = None) -> int:
    """Reset and publish one dirty overlay under one source lock."""
    with _remote_materialization_lock(remote, target_path) as lease:
        _reset_target_to_unlocked(remote, target_path, sha, lease=lease)
        applied = 0 if project_root is None else _apply_uncommitted_unlocked(
            remote, target_path, project_root, diff_text,
            list(untracked or ()), include_paths, overlay_snapshot, lease=lease)
        if content_receipt is not None:
            content_receipt['content_digest'] = lease.measure(target_path)
        return applied


DEFAULT_MCP_PORT = 9174
_MCP_PIDFILE = "/tmp/sandbox-mcp-remote.pid"
REMOTE_MCP_SERVICE = "sandbox-mcp-remote.service"
# A service that dies while it starts is "active" for a moment, then waits
# RestartSec=5 for its next try. Five seconds of checks see that gap.
SERVICE_STAYS_UP_SH = (
    "service_stays_up() { for check in 1 2 3 4 5 6; do "
    f"systemctl --user is-active --quiet {REMOTE_MCP_SERVICE} || return 1; "
    "test \"$check\" = 6 || sleep 1; done; }; "
)
_REMOTE_MCP_ENV = "$HOME/.sandbox/mcp-remote.env"
_REMOTE_MCP_UNIT_ENV = "%h/.sandbox/mcp-remote.env"
_REMOTE_MCP_REVISION_RE = re.compile(r"[0-9a-f]{24}")
_REMOTE_SOURCE_REVISION_RE = re.compile(r"[0-9a-f]{40}")
# Ancestors above the Sandbox home are opened O_PATH: a host may make one
# traverse-only (for example /home at 0711), which O_RDONLY cannot open.
_REMOTE_HOME_NORMALIZE_PROGRAM = r'''import os,stat,sys
home=sys.argv[1]; owner=os.geteuid(); current=''
traverse=getattr(os,'O_PATH',os.O_RDONLY)
fd=os.open('/',traverse|os.O_DIRECTORY)
for part in home.split('/')[1:]:
 current+='/'+part
 child=os.open(part,(os.O_RDONLY if current==home else traverse)|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=fd); info=os.fstat(child)
 mode=stat.S_IMODE(info.st_mode)
 if not stat.S_ISDIR(info.st_mode): raise SystemExit(69)
 if current==home:
  if info.st_uid!=owner or mode&0o002: raise SystemExit(69)
  os.fchmod(child,mode&~0o022); os.fsync(child)
 elif info.st_uid not in {0,owner} or mode&0o022: raise SystemExit(69)
 os.close(fd); fd=child
try: rfd=os.open('runtime',os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=fd)
except FileNotFoundError: rfd=None
if rfd is not None:
 info=os.fstat(rfd); mode=stat.S_IMODE(info.st_mode)
 if not stat.S_ISDIR(info.st_mode) or info.st_uid!=owner or mode&0o002: raise SystemExit(69)
 os.fchmod(rfd,mode&~0o022); os.fsync(rfd); os.close(rfd)
os.close(fd)'''


class RemoteWpControlError(RuntimeError):
    """Stable typed base for remote WP control failures."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


class RemoteWpRefusalError(RemoteWpControlError):
    """The controller proved that it refused dispatch."""


class RemoteWpCompletionUnknown(RemoteWpControlError):
    """Dispatch may have occurred but terminal completion is not proven."""


def _remote_mcp_bind_allowed(bind: str) -> bool:
    """Return whether ``bind`` is private enough for remote MCP.

    HTTPS mode is loopback-only. Tailscale mode may use an address in the
    shared CGNAT range. Refusing every other literal address makes the public
    exposure invariant enforceable before any remote command is built.
    """
    try:
        address = ipaddress.ip_address(bind)
    except ValueError:
        return False
    return address.is_loopback or address in ipaddress.ip_network("100.64.0.0/10")


def _remote_mcp_marker(bind: str, port: int, public_url: str | None = None) -> str:
    value = "|".join((REMOTE_MCP_SERVICE, bind, str(int(port)), public_url or ""))
    return hashlib.sha256(value.encode()).hexdigest()[:24]


def _remote_mcp_revision_sources(root: Path | None = None) -> tuple[Path, ...]:
    """Return the deterministic shipped CLI/MCP source surface."""
    root = root or Path(__file__).resolve().parents[2]
    return runtime_revision_sources(root)


def _remote_mcp_runtime_revision() -> str:
    """Return a non-secret identity for the complete staged runtime surface."""
    return runtime_revision(Path(__file__).resolve().parents[2])


def remote_mcp_service_record(bind: str, port: int, public_url: str | None = None) -> dict:
    if not _remote_mcp_bind_allowed(bind):
        raise ValueError("remote MCP bind must be loopback or a Tailscale address")
    if not isinstance(port, int) or not 1 <= port <= 65535:
        raise ValueError("remote MCP port must be between 1 and 65535")
    return {
        "service_name": REMOTE_MCP_SERVICE,
        "transport": "https" if ipaddress.ip_address(bind).is_loopback else "tailscale",
        "bind": bind,
        "port": port,
        "runtime_revision": _remote_mcp_runtime_revision(),
        "ownership_marker": _remote_mcp_marker(bind, port, public_url),
    }


def _validate_remote_mcp_public_url(public_url: str | None) -> str | None:
    if public_url is None:
        return None
    if not isinstance(public_url, str) or any(char in public_url for char in "\r\n\0"):
        raise ValueError("remote MCP public URL is invalid")
    parsed = urlsplit(public_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc or parsed.username or parsed.password:
        raise ValueError("remote MCP public URL must be an HTTP(S) origin without credentials")
    return public_url


def render_remote_mcp_unit(bind: str, port: int, public_url: str | None = None, *,
                           bound_record: dict | None = None) -> str:
    """Render a non-secret systemd user unit for the remote MCP service."""
    public_url = _validate_remote_mcp_public_url(public_url)
    record = bound_record if bound_record is not None \
        else remote_mcp_service_record(bind, port, public_url)
    if (type(record) is not dict
            or set(record) != {"service_name", "transport", "bind", "port",
                               "runtime_revision", "ownership_marker"}
            or record.get("service_name") != REMOTE_MCP_SERVICE
            or record.get("bind") != bind or record.get("port") != port
            or record.get("transport") != (
                "https" if ipaddress.ip_address(bind).is_loopback else "tailscale")
            or _REMOTE_MCP_REVISION_RE.fullmatch(str(record.get("runtime_revision"))) is None
            or record.get("ownership_marker") != _remote_mcp_marker(bind, port, public_url)):
        raise ValueError("bound remote MCP service record is invalid")
    public_arg = f" --public-url {shlex.quote(public_url)}" if public_url else ""
    return "\n".join((
        "[Unit]",
        "Description=Sandbox remote MCP control plane",
        "After=network-online.target",
        "StartLimitIntervalSec=60",
        "StartLimitBurst=5",
        "",
        "[Service]",
        "Type=simple",
        f"EnvironmentFile={_REMOTE_MCP_UNIT_ENV}",
        f"Environment=SANDBOX_REMOTE_MCP_MARKER={record['ownership_marker']}",
        f"Environment=SANDBOX_REMOTE_MCP_RUNTIME_REVISION={record['runtime_revision']}",
        _control_protocol_unit_line(),
        "WorkingDirectory=%h/sandbox/sb-src",
        "ExecStart=%h/sandbox/sb-src/sb mcp --transport streamable-http "
        f"--bind {shlex.quote(bind)} --port {port}{public_arg}",
        "Restart=on-failure",
        "RestartSec=5",
        # Bounds the install gate's hold of job admission (pins.INSTALL_GATE),
        # which spans this stop on hosts that still need the hold.
        "TimeoutStopSec=30",
        "",
        "[Install]",
        "WantedBy=default.target",
        "",
    ))


def _control_protocol_unit_line() -> str:
    from sandbox.remote_runtime.protocol import unit_environment_line
    return unit_environment_line()


def remote_diagnostics(remote: dict, *, timeout: int = 10,
                       include_processes: bool = False) -> dict:
    """Read authenticated, non-secret host evidence over the HTTPS control plane.

    This deliberately avoids SSH and does not expose job output, command lines,
    paths, credentials, or process identifiers. It is the fallback diagnosis
    path when a VPS accepts TCP but its SSH daemon is overloaded or unavailable.
    """
    base = remote.get("control_url")
    parsed_base = urlsplit(base) if isinstance(base, str) else None
    tailscale_http = bool(
        parsed_base
        and remote.get("control_transport") == "tailscale"
        and parsed_base.scheme == "http"
        and parsed_base.hostname == remote.get("tailscale_host")
    )
    if not isinstance(base, str) or not (base.startswith("https://") or tailscale_http):
        raise RuntimeError("remote diagnostics require an HTTPS control URL")
    headers = control_auth_headers(remote)
    if headers is None:
        raise RuntimeError("remote diagnostics require a provisioned bearer token")
    url = base.rstrip("/") + "/diagnostics"
    if include_processes:
        url += "?processes=1"
    request = urllib.request.Request(url, headers=headers)
    try:
        with _control_urlopen(remote, request, timeout=timeout) as response:
            if response.status != 200:
                raise RuntimeError(f"remote diagnostics returned HTTP {response.status}")
            payload = json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, ValueError) as exc:
        raise RuntimeError("remote diagnostics endpoint is unreachable" + _dns_detail(exc)) from exc
    if not isinstance(payload, dict) or payload.get("ok") is not True:
        raise RuntimeError("remote diagnostics returned an invalid payload")
    if include_processes:
        capabilities = payload.get("capabilities")
        if (
            payload.get("diagnostics_schema") != 2
            or payload.get("transport") != "control"
            or not isinstance(capabilities, list)
            or "process_view" not in capabilities
            or "container_view" not in capabilities
            or not isinstance(payload.get("process_view"), dict)
            or not isinstance(payload.get("containers"), dict)
        ):
            raise RuntimeError(
                "remote diagnostics service does not support process diagnostics"
            )
    sanitized = redact_structure(payload)
    if not isinstance(sanitized, dict):
        raise RuntimeError("remote diagnostics redaction failed")
    return sanitized


class _OriginHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS to a fixed origin address, with SNI and certificate checks for ``host``."""

    def __init__(self, host, *, origin: str, **kwargs):
        super().__init__(host, **kwargs)
        self._origin = origin

    def connect(self):
        sock = socket.create_connection((self._origin, self.port or 443), self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


class _OriginHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, origin: str):
        super().__init__(context=ssl.create_default_context())
        self._origin = origin

    def https_open(self, req):
        return self.do_open(functools.partial(_OriginHTTPSConnection, origin=self._origin),
                            req, context=self._context)


class _ControlNoRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, newurl):
        return None


class _ControlWatch:
    """Lets the caller of a control request end it from another thread.

    It keeps a duplicate of the socket: a shutdown through that ends a read that
    is blocked on the original, also in the headers and below TLS.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._sockets: list = []
        self._ended = False

    def connect(self, create, *args, **kwargs):
        sock = create(*args, **kwargs)
        with self._lock:
            if not self._ended:
                self._sockets.append(sock.dup())
                return sock
        sock.close()
        raise TimeoutError("the control read budget expired")

    def end(self) -> None:
        with self._lock:
            self._ended = True
            sockets, self._sockets = self._sockets, []
        for sock in sockets:
            with sock, contextlib.suppress(OSError):  # The request may be over already.
                sock.shutdown(socket.SHUT_RDWR)

    def connection(self, kind, host, **kwargs):
        made = kind(host, **kwargs)
        made._create_connection = functools.partial(self.connect, made._create_connection)
        return made


class _WatchedHTTPHandler(urllib.request.HTTPHandler):
    def __init__(self, watch: _ControlWatch):
        super().__init__()
        self._watch = watch

    def http_open(self, req):
        return self.do_open(functools.partial(self._watch.connection, http.client.HTTPConnection), req)


class _WatchedHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, watch: _ControlWatch):
        super().__init__()
        self._watch = watch

    def https_open(self, req):
        return self.do_open(functools.partial(self._watch.connection, http.client.HTTPSConnection),
                            req, context=self._context)


# Set only inside a control request that has an absolute deadline.
_CONTROL_WATCH: contextvars.ContextVar = contextvars.ContextVar("sb_control_watch", default=None)


def _control_primary_open(request, timeout):
    """One selected endpoint, without ambient proxies or redirected evidence."""
    watch = _CONTROL_WATCH.get()
    watched = () if watch is None else (_WatchedHTTPHandler(watch), _WatchedHTTPSHandler(watch))
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _ControlNoRedirects(), *watched)
    return opener.open(request, timeout=timeout)


@functools.lru_cache(maxsize=1)
def _control_user_agent() -> str:
    """``sandbox/<version>``; urllib's own name is refused by some proxies (Cloudflare 1010)."""
    try:
        version = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        version = ""
    return f"sandbox/{version}" if re.fullmatch(r"[0-9A-Za-z.+-]{1,32}", version) else "sandbox"


def _control_urlopen(remote: dict, request, timeout, *, direct: bool = False):
    """Open a control request; survive a control host that stops resolving.

    The control endpoint is reached by its DNS name. When that name does not
    resolve (an expired zone, a deleted record) and the remote has a recorded
    ``origin_ipv4``, connect to that address instead: TLS is still verified
    for the control hostname, so this cannot reach a different server. With no
    recorded origin the error names the hostname that failed to resolve.
    Primary requests always exclude proxies and redirects. The legacy direct
    argument remains accepted; joined/Tailscale requests never retry an origin.
    """
    parsed = urlsplit(request.full_url)
    if remote.get('joined') is True:
        try:
            address = ipaddress.ip_address(remote.get('tailscale_host'))
        except (ValueError, TypeError):
            raise urllib.error.URLError('joined control requires a numeric Tailnet address') from None
        networks = (ipaddress.ip_network('100.64.0.0/10'), ipaddress.ip_network('fd7a:115c:a1e0::/48'))
        if (remote.get('control_transport') != 'tailscale'
                or remote.get('control_access') != 'tailnet'
                or not any(address.version == net.version and address in net for net in networks)
                or parsed.scheme not in {'http', 'https'}
                or parsed.hostname != str(address)
                or parsed.username is not None or parsed.password is not None
                or request.has_header('Authorization')):
            raise urllib.error.URLError('joined control refuses public routing or bearer authentication')
    if request.has_proxy() or request.host != parsed.netloc or getattr(request, '_tunnel_host', None):
        raise urllib.error.URLError('proxy host routing is not permitted for control requests')
    if not request.has_header("User-agent"):
        request.add_header("User-Agent", _control_user_agent())
    try:
        return _control_primary_open(request, timeout)
    except urllib.error.URLError as exc:
        if not isinstance(exc.reason, socket.gaierror):
            raise
        origin = remote.get("origin_ipv4")
        try:
            origin = str(ipaddress.IPv4Address(origin)) if origin else None
        except ValueError:
            origin = None
        if remote.get('joined') is True or remote.get('control_transport') == 'tailscale':
            raise urllib.error.URLError(
                f"control host {parsed.hostname} does not resolve in DNS; restore its "
                "selected Tailnet name or address") from exc
        if parsed.scheme != "https" or origin is None:
            raise urllib.error.URLError(
                f"control host {parsed.hostname} does not resolve in DNS; restore its "
                "DNS-only A record to the origin") from exc
        print(f"warning: control host {parsed.hostname} does not resolve in DNS; using the "
              f"recorded origin {origin} (TLS verified for {parsed.hostname})", file=sys.stderr)
        # No proxy, no redirects, no plain HTTP: only this one verified TLS hop,
        # so the bearer token can never follow a redirect to another authority.
        opener = urllib.request.OpenerDirector()
        for handler in (_OriginHTTPSHandler(origin), urllib.request.HTTPErrorProcessor(),
                        urllib.request.HTTPDefaultErrorHandler()):
            opener.add_handler(handler)
        fresh = urllib.request.Request(request.full_url, data=request.data,
                                       headers=dict(request.header_items()),
                                       method=request.get_method())
        return opener.open(fresh, timeout=timeout)


def _dns_detail(exc: BaseException) -> str:
    """The named DNS failure from ``_control_urlopen``, for a caller's message."""
    reason = getattr(exc, "reason", None)
    if isinstance(exc, urllib.error.URLError) and isinstance(reason, str) \
            and "does not resolve in DNS" in reason:
        return ": " + reason[:200]
    return ""


def _remote_control_request(remote: dict, path: str, *, timeout: float = 10,
                            payload: dict | None = None) -> dict:
    """Call one authenticated, bounded remote-control HTTP endpoint."""
    base = remote.get("control_url")
    parsed_base = urlsplit(base) if isinstance(base, str) else None
    tailscale_http = bool(
        parsed_base
        and remote.get("control_transport") == "tailscale"
        and parsed_base.scheme == "http"
        and parsed_base.hostname == remote.get("tailscale_host")
    )
    if not isinstance(base, str) or not (base.startswith("https://") or tailscale_http):
        raise RuntimeError("remote control requires an HTTPS control URL")
    headers = control_auth_headers(remote)
    if headers is None:
        raise RuntimeError("remote control requires a provisioned bearer token")
    data = None
    if payload is not None:
        data = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(base.rstrip("/") + path, data=data, headers=headers,
                                     method="POST" if data is not None else "GET")
    try:
        with _control_urlopen(remote, request, timeout=max(float(timeout), 0.001)) as response:
            if response.status != 200:
                raise RuntimeError(f"remote control returned HTTP {response.status}")
            raw = response.read(16 * 1024 * 1024 + 1)
            if len(raw) > 16 * 1024 * 1024:
                raise RuntimeError("remote control response is too large")
            result = json.loads(raw.decode("utf-8"))
    except urllib.error.HTTPError as exc:
        # The service answered: say what it said rather than "unreachable".
        raise RuntimeError(f"remote control returned HTTP {exc.code}") from exc
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, ValueError) as exc:
        raise RuntimeError("remote control endpoint is unreachable" + _dns_detail(exc)) from exc
    if not isinstance(result, dict):
        raise RuntimeError("remote control returned an invalid payload")
    return result


def remote_resource_request(remote: dict, payload: dict, *, timeout: int) -> dict:
    """Run a fixed resource observation/reviewed-cleanup contract over control HTTP."""
    result = _remote_control_request(remote, "/resources", timeout=timeout, payload=payload)
    if result.get("resource_schema") != 1:
        raise RuntimeError("remote resource service does not support resource schema 1")
    return result


def remote_host_memory_request(remote: dict, payload: dict, *, timeout_seconds=None) -> dict:
    """Send one strict host-memory action over authenticated control only."""
    from sandbox.resources.host_memory.remote import validate_request

    request = validate_request(payload)
    budget = request.get("budget_seconds", 15)
    if isinstance(budget, bool) or not isinstance(budget, (int, float)):
        raise ValueError("host-memory budget is invalid")
    timeout = min(max(int(budget) + 5, 5), 305)
    if timeout_seconds is not None:
        if (isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float))
                or not math.isfinite(timeout_seconds) or timeout_seconds <= 0):
            raise ValueError('host-memory transport deadline is invalid')
        timeout = min(float(budget), timeout_seconds)
    return _remote_control_request(
        remote, "/resources", timeout=timeout, payload=request,
    )


def remote_wp_cli(
    remote: dict,
    *,
    project_slug: str,
    label: str,
    argv: list[str],
    timeout: int,
    allow_missing: bool = False,
    strict_runtime: bool = False,
) -> dict:
    """Run bounded WP-CLI against an existing deploy over authenticated control.

    Unless strict mode is requested (``strict_runtime`` or
    ``SANDBOX_STRICT_RUNTIME=1``), the request also declares this controller's
    control protocol, so a migrated runtime on another revision serves it when
    that protocol is compatible. Older runtimes ignore the extra field and keep
    requiring the exact revision.
    """
    from sandbox.remote_runtime.protocol import local_protocol
    from sandbox.remote_runtime.verdict import strict_requested
    from sandbox.jobs.models import validate_argv
    from sandbox.services.redaction import require_safe_argv

    if not isinstance(project_slug, str) or not re.fullmatch(
            r"[a-z0-9][a-z0-9._-]{0,62}", project_slug):
        raise ValueError("remote WordPress project identity is invalid")
    if not isinstance(label, str) or not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", label):
        raise ValueError("remote WordPress instance label is invalid")
    if isinstance(timeout, bool) or not isinstance(timeout, int) or not 1 <= timeout <= 3600:
        raise ValueError("remote WordPress timeout must be between 1 and 3600 seconds")
    try:
        validated_argv = validate_argv(argv)
        require_safe_argv(validated_argv)
    except ValueError:
        raise ValueError("remote WordPress requires a safe, explicit argv list") from None
    from sandbox.wp_argv import requires_stdin
    if requires_stdin(validated_argv):
        raise RemoteWpRefusalError(
            "stdin_unsupported",
            "remote WordPress does not support stdin; pass the value as an argument, or for eval-file, a path",
        )
    service = remote.get("mcp_service") if isinstance(remote, dict) else None
    marker = service.get("ownership_marker") if isinstance(service, dict) else None
    if not isinstance(marker, str) or not _REMOTE_MCP_REVISION_RE.fullmatch(marker):
        raise RemoteWpRefusalError(
            "remote_service_ownership_unavailable",
            "remote service ownership evidence is unavailable; update the registered remote",
        )
    revision = _remote_mcp_runtime_revision()
    payload = {
        "schema_version": 1, "action": "wp_cli", "project_slug": project_slug,
        "label": label, "argv": list(validated_argv), "timeout_seconds": timeout,
        "expected_runtime_revision": revision,
        "expected_ownership_marker": marker,
    }
    strict = strict_requested(strict_runtime)
    if strict:
        payload["strict_runtime"] = True
    else:
        payload["control_protocol"] = local_protocol().encode()
    if allow_missing:
        payload["allow_missing"] = True
    try:
        result = _remote_control_request(
            remote, "/wp-cli", timeout=timeout + 10, payload=payload,
        )
    except (OSError, RuntimeError, ValueError, TimeoutError):
        raise RemoteWpCompletionUnknown(
            "remote_wp_transport_unknown",
            "remote WP-CLI control result was unavailable; completion is unknown and was not retried",
        ) from None
    if result.get("wp_cli_schema") != 1 or result.get("transport") != "control":
        raise RemoteWpCompletionUnknown(
            "remote_wp_contract_unknown",
            "remote WP-CLI returned an unsupported control contract; completion is unknown",
        )
    error = result.get("error") if isinstance(result.get("error"), dict) else {}
    if result.get("ok") is not True:
        code = error.get("code")
        if code in {"runtime_revision_mismatch", "runtime_protocol_incompatible"}:
            raise RemoteWpRefusalError(
                code, "remote runtime revision refused, nothing ran: " + _runtime_mismatch_text(remote, revision))
        if code == "remote_service_ownership_unknown":
            raise RemoteWpRefusalError(code, "remote service ownership could not be proven")
        if code == "output_too_large":
            raise RemoteWpCompletionUnknown(
                code,
                "remote WP-CLI output was incomplete; completion is unknown and was not retried",
            )
        messages = {
            "remote_deploy_not_found": "no existing remote deployment was found for this project",
            "remote_instance_unavailable": "the deployed remote project has no registered instance",
            "remote_instance_ambiguous": "the deployed remote project label is ambiguous",
            "unsupported_project_kind": "the selected remote deployment is not a WordPress project",
            "unsafe_argv": "remote WordPress argv was refused by the controller",
            "remote_deploy_path_unsafe": "the remote deployment path is unsafe",
            "remote_deploy_path_changed": "the remote deployment path changed before dispatch",
            "host_file_staging_unsupported": (
                "remote WordPress host-file staging commands are unsupported"
            ),
            "stdin_unsupported": (
                "remote WordPress does not support stdin; pass the value as an argument, or for eval-file, a path"
            ),
        }
        raise RemoteWpRefusalError(
            str(code or "remote_wp_refused"),
            messages.get(code, "remote WP-CLI control request was refused"),
        )
    attested = result.get("runtime_revision")
    revision_ok = attested == revision or (
        not strict and result.get("revision_check") == "protocol"
        and isinstance(attested, str) and _REMOTE_MCP_REVISION_RE.fullmatch(attested) is not None
    )
    if result.get("ownership") != "proven" or not revision_ok:
        raise RemoteWpCompletionUnknown(
            "remote_wp_attestation_unknown",
            "remote WP-CLI response lacks exact ownership and revision evidence; completion is unknown",
        )
    if any(not isinstance(result.get(field), expected) for field, expected in (
        ("stdout", str), ("stderr", str), ("exit_code", int), ("instance", str),
    )) or isinstance(result.get("exit_code"), bool) or not result.get("instance"):
        raise RemoteWpCompletionUnknown(
            "remote_wp_envelope_unknown",
            "remote WP-CLI returned an invalid result envelope; completion is unknown",
        )
    status, exit_code = result.get("status"), result["exit_code"]
    overflow = error.get("code") == "wp_cli_output_overflow"
    mapping_valid = (
        (status == "complete" and exit_code == 0)
        or (status == "failed" and exit_code not in {0, 124} and not overflow)
        or (status == "unknown" and (
            exit_code == 124 or (exit_code == 125 and overflow)
        ))
    )
    if not mapping_valid:
        raise RemoteWpCompletionUnknown(
            "remote_wp_completion_invalid",
            "remote WP-CLI returned an invalid completion state; completion is unknown",
        )
    return result


def remote_inventory(remote: dict, *, timeout: int = 15,
                     mode: str = "fast") -> dict:
    """Read the safe hosted-instance and host-resource dashboard inventory."""
    if mode not in {"fast", "deep"}:
        raise ValueError("remote inventory mode must be fast or deep")
    path = "/inventory?deep=1" if mode == "deep" else "/inventory"
    result = _remote_control_request(remote, path,
                                     timeout=max(timeout, 210) if mode == "deep" else timeout)
    if result.get("inventory_schema") != 1 or result.get("transport") != "control":
        raise RuntimeError("remote service does not support inventory schema 1")
    sanitized = redact_structure(result)
    if not isinstance(sanitized, dict):
        raise RuntimeError("remote inventory redaction failed")
    return sanitized


_SSH_DIAGNOSTICS_COMMAND = "\n".join((
    "set -eu",
    "awk '",
    '$1 == "MemTotal:" {',
    "  saw_total=1",
    '  if ($2 ~ /^[0-9]+$/ && $2 > 0) { total=$2; valid_total=1 }',
    "}",
    '$1 == "MemAvailable:" {',
    "  saw_available=1",
    '  if ($2 ~ /^[0-9]+$/) { available=$2; valid_available=1 }',
    "}",
    "END {",
    "  if (!saw_total || !valid_total || !saw_available || !valid_available || available > total) exit 1",
    "  used=total-available",
    '  printf "memory_total_mb=%d\\n", int(total/1024)',
    '  printf "memory_used_mb=%d\\n", int(used/1024)',
    '  printf "memory_available_mb=%d\\n", int(available/1024)',
    '  printf "memory_used_percent=%.2f\\n", (used*100/total)',
    "}' /proc/meminfo",
    "awk '{print \"load_1m=\"$1}' /proc/loadavg",
    'df -Pk "$HOME" | awk \'NR == 2 {print "disk_free_mb=" int($4/1024)}\'',
    "",
))


def _parse_ssh_diagnostics(stdout: str) -> dict:
    """Parse only the fixed aggregate fields emitted by the SSH probe."""
    integer_fields = {
        "memory_total_mb", "memory_used_mb", "memory_available_mb", "disk_free_mb",
    }
    float_fields = {"memory_used_percent", "load_1m"}
    fields = integer_fields | float_fields
    values = {}
    for line in (stdout or "").splitlines():
        key, separator, raw = line.partition("=")
        if not separator or key not in fields:
            continue
        raw = raw.strip()
        if key in values or not raw:
            raise RuntimeError("remote SSH diagnostics returned an invalid payload")
        try:
            values[key] = float(raw) if key in float_fields else int(raw)
        except ValueError:
            raise RuntimeError("remote SSH diagnostics returned an invalid payload") from None
    if values.keys() != fields:
        raise RuntimeError("remote SSH diagnostics returned an invalid payload")

    total = values["memory_total_mb"]
    used = values["memory_used_mb"]
    available = values["memory_available_mb"]
    disk_free = values["disk_free_mb"]
    integer_limit = (1 << 63) - 1
    if (
        total <= 0
        or any(value < 0 or value > integer_limit for value in (total, used, available, disk_free))
        or used > total
        or available > total
        or abs(total - available - used) > 1
    ):
        raise RuntimeError("remote SSH diagnostics returned an invalid payload")

    used_percent = values["memory_used_percent"]
    load_1m = values["load_1m"]
    if (
        not math.isfinite(used_percent)
        or not 0 <= used_percent <= 100
        or not math.isfinite(load_1m)
        or load_1m < 0
    ):
        raise RuntimeError("remote SSH diagnostics returned an invalid payload")
    return values


_SSH_PROCESS_LIMIT = 100
_SSH_PROCESS_NAME_LIMIT = 64
_SSH_PROCESS_COMMAND = "\n".join((
    "set -u",
    "printf '%s\\n' __SANDBOX_PS_BEGIN__",
    "if command -v ps >/dev/null 2>&1; then",
    "  LC_ALL=C ps -eo pid=,ppid=,pcpu=,pmem=,rss=,comm= 2>/dev/null | LC_ALL=C sort -k5,5nr | head -n 101",
    "fi",
    "printf '%s\\n' __SANDBOX_PS_END__",
    "printf '%s\\n' __SANDBOX_DOCKER_BEGIN__",
    "if docker version >/dev/null 2>&1; then",
    "  printf '%s\\n' __SANDBOX_DOCKER_AVAILABLE__",
    "  docker stats --no-stream --format '{{json .}}' 2>/dev/null | head -n 101 || true",
    "fi",
    "printf '%s\\n' __SANDBOX_DOCKER_END__",
    "",
))


def _safe_observed_name(value: str) -> str:
    """Return a bounded process identity without exposing paths or secret-like text."""
    value = value.strip()
    lowered = value.lower()
    if (
        not value
        or len(value) > _SSH_PROCESS_NAME_LIMIT
        or not re.fullmatch(r"[A-Za-z0-9_.-]+", value)
        or any(part in lowered for part in ("secret", "token", "password", "passwd", "private-key", "apikey", "api_key"))
    ):
        return "redacted"
    return value


def _bounded_number(raw: str, *, maximum: float, integer: bool = False):
    try:
        value = int(raw) if integer else float(raw.rstrip("%"))
    except (TypeError, ValueError):
        raise ValueError("invalid numeric value") from None
    if value < 0 or value > maximum or (not integer and not math.isfinite(value)):
        raise ValueError("invalid numeric value")
    return value


def _parse_memory_bytes(raw: str) -> int:
    match = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)\s*(B|KiB|MiB|GiB|TiB)", raw.strip())
    if not match:
        raise ValueError("unsupported memory unit")
    value = float(match.group(1))
    multiplier = {"B": 1, "KiB": 1024, "MiB": 1024 ** 2, "GiB": 1024 ** 3, "TiB": 1024 ** 4}[match.group(2)]
    result = value * multiplier
    if not math.isfinite(result) or result < 0 or result > (1 << 63) - 1:
        raise ValueError("invalid memory value")
    return int(result)


def _extract_probe_section(stdout: str, begin: str, end: str) -> list[str] | None:
    lines = (stdout or "").splitlines()
    try:
        start = lines.index(begin) + 1
        stop = lines.index(end, start)
    except ValueError:
        return None
    return lines[start:stop]


def _parse_ssh_process_view(stdout: str) -> tuple[dict, dict]:
    limitations = [
        "Point-in-time samples can drift immediately after observation.",
        "CPU is the ps lifetime average, not an instantaneous utilization sample.",
        "Grouped CPU can exceed 100 percent on multicore hosts, and grouping by comm is heuristic.",
        "RSS includes resident pages and can double-count shared memory across processes.",
    ]
    base = {
        "observed_at": datetime.now(timezone.utc).isoformat(),
        "snapshot": "point_in_time",
        "cpu_semantics": "ps_lifetime_average",
        "limits": {"max_rows": _SSH_PROCESS_LIMIT, "name_chars": _SSH_PROCESS_NAME_LIMIT},
        "observed_count": 0,
        "truncated": False,
        "processes": [],
        "apps": [],
        "limitations": limitations,
    }
    ps_lines = _extract_probe_section(stdout, "__SANDBOX_PS_BEGIN__", "__SANDBOX_PS_END__")
    if not ps_lines:
        return ({**base, "status": "unavailable"}, _unavailable_container_view())

    processes = []
    malformed = 0
    for line in ps_lines[:_SSH_PROCESS_LIMIT + 1]:
        parts = line.strip().split(None, 5)
        if len(parts) != 6:
            malformed += 1
            continue
        try:
            pid = _bounded_number(parts[0], maximum=(1 << 31) - 1, integer=True)
            _bounded_number(parts[1], maximum=(1 << 31) - 1, integer=True)
            cpu = _bounded_number(parts[2], maximum=1_000_000)
            _bounded_number(parts[3], maximum=100)
            # Reserve headroom for the bounded per-app sum as well as each row.
            rss_kib = _bounded_number(
                parts[4], maximum=((1 << 63) - 1) // 1024 // _SSH_PROCESS_LIMIT,
                integer=True,
            )
        except ValueError:
            malformed += 1
            continue
        processes.append({
            "pid": pid,
            "name": _safe_observed_name(parts[5]),
            "cpu_percent": cpu,
            "rss_bytes": rss_kib * 1024,
        })
    observed_count = len(processes) + malformed
    truncated = len(ps_lines) > _SSH_PROCESS_LIMIT
    processes = processes[:_SSH_PROCESS_LIMIT]
    processes.sort(key=lambda row: (-row["cpu_percent"], -row["rss_bytes"], row["name"], row["pid"]))
    grouped = {}
    for row in processes:
        app = grouped.setdefault(row["name"], {"name": row["name"], "process_count": 0, "cpu_percent": 0.0, "rss_bytes": 0})
        app["process_count"] += 1
        app["cpu_percent"] += row["cpu_percent"]
        app["rss_bytes"] += row["rss_bytes"]
    apps = sorted(grouped.values(), key=lambda row: (-row["cpu_percent"], -row["rss_bytes"], row["name"]))
    for app in apps:
        app["cpu_percent"] = round(app["cpu_percent"], 4)
    process_view = {
        **base,
        "status": "partial" if malformed or truncated else "complete",
        "grouping_key": "comm",
        "observed_count": observed_count,
        "truncated": truncated,
        "processes": processes,
        "apps": apps,
    }
    return process_view, _parse_container_view(stdout)


def _unavailable_container_view() -> dict:
    return {
        "status": "unavailable", "source": "docker_stats_no_stream",
        "overlaps_host_processes": True, "observed_count": 0, "truncated": False,
        "rows": [], "limitations": ["Docker is optional and is queried only without sudo."],
    }


def _parse_container_view(stdout: str) -> dict:
    lines = _extract_probe_section(stdout, "__SANDBOX_DOCKER_BEGIN__", "__SANDBOX_DOCKER_END__")
    if not lines or lines[0] != "__SANDBOX_DOCKER_AVAILABLE__":
        return _unavailable_container_view()
    lines = lines[1:]
    rows = []
    malformed = 0
    for line in lines[:_SSH_PROCESS_LIMIT + 1]:
        try:
            item = json.loads(line)
            usage = str(item["MemUsage"]).split("/", 1)[0].strip()
            rows.append({
                "name": _safe_observed_name(str(item["Name"])),
                "cpu_percent": _bounded_number(str(item["CPUPerc"]), maximum=1_000_000),
                "memory_used_bytes": _parse_memory_bytes(usage),
                "memory_percent": _bounded_number(str(item["MemPerc"]), maximum=100),
                "pids": _bounded_number(str(item["PIDs"]), maximum=(1 << 31) - 1, integer=True),
            })
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            malformed += 1
    truncated = len(lines) > _SSH_PROCESS_LIMIT
    rows = rows[:_SSH_PROCESS_LIMIT]
    rows.sort(key=lambda row: (-row["cpu_percent"], -row["memory_used_bytes"], row["name"]))
    return {
        "status": "partial" if malformed or truncated else "complete",
        "source": "docker_stats_no_stream", "overlaps_host_processes": True,
        "observed_count": len(rows) + malformed, "truncated": truncated, "rows": rows,
        "limitations": [
            "Container rows overlap host processes and are never added to process totals.",
            "Memory units are limited to B, KiB, MiB, GiB, and TiB.",
        ],
    }


def remote_ssh_diagnostics(remote: dict, *, timeout: int = 10, include_processes: bool = False) -> dict:
    """Compatibility guard: diagnostics are service-backed and never use SSH."""
    raise RuntimeError(
        "direct SSH diagnostics are no longer supported; use authenticated remote diagnostics"
    )


REMOTE_DOCKER_ADDRESS_POOLS = (
    # The /12 must use its canonical network boundary. Docker's built-in pools
    # begin at 172.17/16, but the enclosing configurable pool is 172.16/12.
    {"base": "172.16.0.0/12", "size": 24},
    {"base": "10.201.0.0/16", "size": 24},
    {"base": "10.202.0.0/16", "size": 24},
)


# This is deliberately separate from ``remote_docker_pool``.  That command
# plans a reviewed daemon configuration transaction; admission is a read-only
# preflight that must prove the currently configured pool and every currently
# allocated user-defined subnet before a deploy/staging side effect begins.
_REMOTE_NETWORK_CAPACITY_PROGRAM = r'''
import hashlib
import ipaddress
import json
from pathlib import Path
import subprocess

CONFIG = Path("/etc/docker/daemon.json")
MAX_SUBNETS = 1000000
MAX_NETWORKS = 10000


def emit(value):
    print(json.dumps(value, separators=(",", ":"), sort_keys=True))


def fail(code, reason):
    emit({"ok": False, "status": "unavailable", "code": code,
          "reason": reason})
    raise SystemExit(0)


def run(argv, timeout):
    try:
        return subprocess.run(argv, capture_output=True, text=True,
                              timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError):
        return None


def opaque(kind, value):
    digest = hashlib.sha256(str(value).encode("utf-8", errors="replace")).hexdigest()
    return kind + "-" + digest[:20]


def load_pools():
    # Absent or empty pools are a proven state; a failed read is not, so it
    # gets its own code and is never reported as missing pool evidence.
    try:
        config = json.loads(CONFIG.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        fail("docker_address_pools_unavailable", "daemon address-pool configuration is unavailable")
    except (OSError, UnicodeError, ValueError):
        fail("docker_address_pools_unreadable", "daemon address-pool configuration could not be read")
    rows = config.get("default-address-pools") if isinstance(config, dict) else None
    if not isinstance(rows, list) or not rows:
        fail("docker_address_pools_unavailable", "daemon address-pool configuration is unavailable")
    result = []
    for item in rows:
        if not isinstance(item, dict):
            fail("docker_address_pools_invalid", "daemon address-pool configuration is invalid")
        try:
            base = ipaddress.ip_network(item.get("base"), strict=True)
            size = item.get("size")
        except (TypeError, ValueError):
            fail("docker_address_pools_invalid", "daemon address-pool configuration is invalid")
        if (base.version != 4 or not base.is_private or isinstance(size, bool)
                or not isinstance(size, int) or size < base.prefixlen or size > 30):
            fail("docker_address_pools_invalid", "daemon address-pool configuration is invalid")
        capacity = 1 << (size - base.prefixlen)
        if capacity < 1 or capacity > MAX_SUBNETS:
            fail("docker_address_pools_invalid", "daemon address-pool configuration exceeds probe bounds")
        result.append({
            "base": base, "size": size,
            "id": opaque("pool", str(base) + "/" + str(size)),
            "units": set(),
        })
    for left_index, left in enumerate(result):
        for right in result[left_index + 1:]:
            if left["base"].overlaps(right["base"]):
                fail("docker_address_pools_invalid", "daemon address pools overlap")
    return result


def owner_class(labels):
    labels = labels if isinstance(labels, dict) else {}
    project = labels.get("com.docker.compose.project")
    working = str(labels.get("com.docker.compose.project.working_dir") or "")
    if (isinstance(project, str) and project.startswith("sandbox-")) or \
            "/sandbox/" in working or working.endswith("/sandbox"):
        return "sandbox"
    if isinstance(project, str) and project:
        return "foreign"
    return "unattributed"


def units_for(subnet, pool):
    if not subnet.subnet_of(pool["base"]):
        return ()
    unit_prefix = pool["size"]
    unit_size = 1 << (32 - unit_prefix)
    first = (int(subnet.network_address) - int(pool["base"].network_address)) // unit_size
    count = 1 << max(unit_prefix - subnet.prefixlen, 0)
    if first < 0 or first + count > (1 << (unit_prefix - pool["base"].prefixlen)):
        return ()
    return range(first, first + count)


pools = load_pools()
ids = run(["docker", "network", "ls", "--no-trunc", "-q"], 20)
if ids is None or ids.returncode != 0:
    fail("docker_network_inventory_unavailable", "Docker network inventory is unavailable")
network_ids = [value.strip() for value in (ids.stdout or "").splitlines() if value.strip()]
if len(network_ids) > MAX_NETWORKS or len(set(network_ids)) != len(network_ids):
    emit({"ok": True, "status": "partial", "reason": "network_inventory_ambiguous"})
    raise SystemExit(0)
rows = []
if network_ids:
    inspected = run(["docker", "network", "inspect", *network_ids], 30)
    if inspected is None or inspected.returncode != 0:
        fail("docker_network_inventory_unavailable", "Docker network inventory is unavailable")
    try:
        rows = json.loads(inspected.stdout or "[]")
    except (TypeError, ValueError):
        fail("docker_network_inventory_invalid", "Docker network inventory is invalid")
    if not isinstance(rows, list):
        fail("docker_network_inventory_invalid", "Docker network inventory is invalid")
    if len(rows) != len(network_ids):
        emit({"ok": True, "status": "partial", "reason": "network_inventory_incomplete"})
        raise SystemExit(0)
    observed_ids = [row.get("Id") if isinstance(row, dict) else None for row in rows]
    if (any(not isinstance(value, str) or not value for value in observed_ids)
            or len(set(observed_ids)) != len(observed_ids)
            or set(observed_ids) != set(network_ids)):
        emit({"ok": True, "status": "partial", "reason": "network_inventory_ambiguous"})
        raise SystemExit(0)

allocations = {}
ownership = {"sandbox": 0, "foreign": 0, "unattributed": 0}
collisions = set()
unknown_networks = 0
for row in rows:
    if not isinstance(row, dict):
        unknown_networks += 1
        continue
    name = str(row.get("Name") or "")
    if name in {"bridge", "host", "none"}:
        continue
    labels = row.get("Labels") if isinstance(row.get("Labels"), dict) else {}
    owner = owner_class(labels)
    ipam = row.get("IPAM") if isinstance(row.get("IPAM"), dict) else {}
    configs = ipam.get("Config") if isinstance(ipam.get("Config"), list) else None
    if not configs:
        unknown_networks += 1
        continue
    for config in configs:
        if not isinstance(config, dict) or not config.get("Subnet"):
            unknown_networks += 1
            continue
        try:
            subnet = ipaddress.ip_network(config.get("Subnet"), strict=False)
        except (TypeError, ValueError):
            unknown_networks += 1
            continue
        if subnet.version != 4:
            continue
        matched = False
        for pool in pools:
            units = units_for(subnet, pool)
            if not units:
                continue
            matched = True
            for unit in units:
                key = (pool["id"], unit)
                previous = allocations.get(key)
                if previous is None:
                    allocations[key] = owner
                else:
                    # A pool unit may be claimed by only one user-defined
                    # network.  Even a same-owner duplicate is ambiguous: it
                    # can be a stale/duplicated daemon observation, so never
                    # treat it as two known allocations or free capacity.
                    collisions.add(key)
        if not matched:
            # A valid subnet outside the configured default pools is not an
            # allocation from those pools, but its presence is still retained
            # as bounded evidence through the network inventory status.
            continue

if unknown_networks:
    emit({"ok": True, "status": "partial", "reason": "network_ipam_unavailable",
          "unknown_network_count": unknown_networks})
    raise SystemExit(0)

if collisions:
    emit({"ok": True, "status": "partial", "reason": "network_allocation_conflict",
          "collision_count": len(collisions)})
    raise SystemExit(0)

for owner in ownership:
    ownership[owner] = sum(value == owner for value in allocations.values())
pool_rows = []
for pool in pools:
    total = 1 << (pool["size"] - pool["base"].prefixlen)
    allocated = sum(key[0] == pool["id"] for key in allocations)
    pool_rows.append({"pool_id": pool["id"], "capacity_subnets": total,
                      "allocated_subnets": allocated,
                      "usable_subnets": total - allocated})
total = sum(item["capacity_subnets"] for item in pool_rows)
allocated = len(allocations)
emit({
    "ok": True, "status": "complete",
    "pools": pool_rows,
    "totals": {"total_subnets": total, "allocated_subnets": allocated,
               "usable_subnets": total - allocated},
    "ownership": {
        "sandbox_allocated_subnets": ownership["sandbox"],
        "foreign_allocated_subnets": ownership["foreign"],
        "unattributed_allocated_subnets": ownership["unattributed"],
    },
})
'''


class NetworkCapacityAdmissionError(RuntimeError):
    """A remote operation was refused before any deploy/staging side effect."""

    def __init__(self, decision: dict):
        self.decision = decision
        code = decision.get("code") or "docker_network_capacity_unavailable"
        # Keep the public exception bounded and machine-readable.  All values
        # in ``decision`` are produced by the redacted policy evaluator (opaque
        # IDs only), so callers can surface this without forwarding probe
        # paths, names, or command lines.
        super().__init__(json.dumps({
            "code": code,
            "status": decision.get("status", "blocked"),
            "resource_class": decision.get("resource_class"),
            "resource_kind": decision.get("resource_kind"),
            "owner_classes": decision.get("owner_classes"),
            "capacity": decision.get("capacity"),
            "evidence": decision.get("evidence"),
            "recovery": decision.get("recovery"),
            "retryable": decision.get("retryable") is True,
            "side_effects": decision.get("side_effects"),
        }, sort_keys=True))


def remote_network_capacity_admission(
    remote: dict,
    *,
    required_subnets: int = 1,
    remote_name: str | None = None,
    timeout: int = 60,
) -> dict:
    """Probe configured Docker pools and evaluate explicit usable capacity.

    A probe that gave no answer is read-only and runs once more: a busy Docker
    or a dropped SSH connection usually answers the second time.
    """
    from sandbox.resources.network_capacity import worth_a_second_probe

    probe = functools.partial(
        _network_capacity_decision, remote, required_subnets=required_subnets,
        remote_name=remote_name, timeout=timeout)
    decision = probe()
    return probe() if worth_a_second_probe(decision) else decision


def _network_capacity_decision(remote: dict, *, required_subnets: int,
                               remote_name: str | None, timeout: int) -> dict:
    from sandbox.resources.network_capacity import (
        evaluate_network_capacity, mark_unchecked, range_store_unavailable)

    if isinstance(required_subnets, bool) or not isinstance(required_subnets, int) \
            or required_subnets < 0:
        raise ValueError("required_subnets must be a non-negative integer")
    if required_subnets == 0:
        return {
            "ok": True,
            "status": "skipped",
            "reason": "zero_subnets_required",
            "required_subnets": 0,
        }
    if (isinstance(timeout, bool) or not isinstance(timeout, int)
            or timeout < 1 or timeout > _NETWORK_CAPACITY_MAX_TIMEOUT_SECONDS):
        raise ValueError(
            "network capacity probe timeout must be an integer between 1 and "
            f"{_NETWORK_CAPACITY_MAX_TIMEOUT_SECONDS} seconds"
        )
    import base64

    encoded = base64.b64encode(_REMOTE_NETWORK_CAPACITY_PROGRAM.encode()).decode()
    command = "sudo -n python3 -c " + shlex.quote(
        "import base64;exec(base64.b64decode(" + repr(encoded) + "))"
    )
    try:
        result = ssh_run(remote, command, timeout=max(1, int(timeout)))
    except Exception:
        result = None
    payload = None
    output = getattr(result, "stdout", "") if result is not None else ""
    candidates = []
    if isinstance(output, str):
        for line in output.splitlines():
            try:
                candidate = json.loads(line)
            except (TypeError, ValueError):
                continue
            if isinstance(candidate, dict):
                candidates.append(candidate)
    if len(candidates) == 1:
        payload = candidates[0]
    elif len(candidates) > 1:
        payload = {"status": "unavailable", "reason": "probe_output_ambiguous"}
    else:
        payload = {"status": "unavailable", "reason": "probe_output_unavailable"}
    if getattr(result, "returncode", 1) != 0 and payload.get("status") == "complete":
        payload = {"status": "unavailable", "reason": "probe_failed"}
    decision = evaluate_network_capacity(
        payload, required_subnets=required_subnets, remote_name=remote_name,
    )
    # Spec 063 (research R4 revision): range capacity can only change a
    # missing-pool or pool-exhausted outcome, so only those consult the
    # remote range store, count-only. Allocation happens in the runtime.
    if decision.get("code") == "docker_network_subnet_exhausted" or \
            (decision.get("evidence") or {}).get("reason") == "missing_pool_evidence" or \
            payload.get("code") == "docker_address_pools_unreadable":
        from sandbox.remote_network.ranges import RangeError
        from sandbox.remote_network.store import STORE_UNAVAILABLE, RangeStore
        try:
            ranged = RangeStore(remote, ssh_run).stats()
        except RangeError as exc:
            if exc.code == STORE_UNAVAILABLE:
                return range_store_unavailable(remote_name, required_subnets)
            return decision
        return evaluate_network_capacity(
            payload, required_subnets=required_subnets, remote_name=remote_name,
            range_evidence=ranged,
        )
    return mark_unchecked(decision)


# Short names make the pre-staging seam easy to inject in focused tests and
# preserve one feature-owned implementation.
remote_network_capacity = remote_network_capacity_admission


_PLAN_DIGEST_RE = re.compile(r"[0-9a-f]{16}")
# One inspect line per running container: restart policy, then compose project.
_POOL_INSPECT_FORMAT = ('{{.HostConfig.RestartPolicy.Name}}\t'
                        '{{index .Config.Labels "com.docker.compose.project"}}')


def docker_pool_plan_digest(hosted_targets, other_running_containers: int) -> str:
    """Spec 063 R8: digest of what a pool restart would restart."""
    encoded = json.dumps([sorted(hosted_targets), other_running_containers],
                         separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()[:16]


def _remote_docker_pool_program(*, confirm: bool, recover_interrupted: bool = False,
                                expected_running: int | None = None,
                                expected_removed: int = 0,
                                recovery_since: str | None = None,
                                hosted=(), plan_digest: str | None = None) -> str:
    """Build the fixed, non-interactive host-pool transaction.

    ``hosted`` is ``[[project/environment, compose project], ...]`` from the
    controller's hosting inventory; ``plan_digest`` binds an apply to the plan.
    """
    desired = json.dumps(list(REMOTE_DOCKER_ADDRESS_POOLS), sort_keys=True)
    hosted_json = json.dumps(sorted([str(target), str(project)] for target, project in hosted))
    return f'''import datetime, fcntl, hashlib, ipaddress, json, os, pathlib, shutil, subprocess, sys, tempfile, time
CONFIG = pathlib.Path("/etc/docker/daemon.json")
LOCK = pathlib.Path("/run/lock/sandbox-docker-pool.lock")
DESIRED = json.loads({desired!r})
APPLY = {confirm!r}
RECOVER_INTERRUPTED = {recover_interrupted!r}
EXPECTED_RUNNING = {expected_running!r}
EXPECTED_REMOVED = {expected_removed!r}
RECOVERY_SINCE = {recovery_since!r}
HOSTED = json.loads({hosted_json!r})
PLAN_DIGEST = {plan_digest!r}
INSPECT_FORMAT = {_POOL_INSPECT_FORMAT!r}

def plan_digest(targets, other):
    encoded = json.dumps([sorted(targets), other], separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()[:16]

class PlanChanged(Exception):
    def __init__(self, digest, other):
        super().__init__("plan changed")
        self.digest, self.other = digest, other

def observe(ids):
    """Restart policies and the count of running containers outside HOSTED."""
    policies, other = [], 0
    if ids:
        inspected = run(["docker", "inspect", "--format", INSPECT_FORMAT, *sorted(ids)],
                        timeout=60).stdout.splitlines()
        projects = {{project for _, project in HOSTED}}
        for line in inspected:
            policy, _, project = line.partition("\t")
            policies.append(policy.strip() or "no")
            if project.strip() not in projects:
                other += 1
    return policies, other, plan_digest([target for target, _ in HOSTED], other)

def run(argv, timeout=60, check=True):
    result = subprocess.run(argv, text=True, capture_output=True, timeout=timeout, check=False)
    if check and result.returncode != 0:
        raise RuntimeError(argv[0] + " failed")
    return result

def running_ids():
    # Full IDs, as ``docker inspect`` reports them: recovery compares the two.
    return set(filter(None, run(["docker", "ps", "-q", "--no-trunc"], timeout=30).stdout.splitlines()))

def recover(expected, budget_seconds=180):
    deadline = time.monotonic() + budget_seconds
    missing = sorted(expected - running_ids())
    for container_id in missing:
        remaining = deadline - time.monotonic()
        if remaining <= 1:
            break
        run(["docker", "start", container_id], timeout=min(10, max(1, int(remaining))), check=False)
    settle_deadline = min(deadline, time.monotonic() + 30)
    while time.monotonic() < settle_deadline:
        remaining = expected - running_ids()
        if not remaining:
            return 0
        time.sleep(2)
    return len(expected - running_ids())

def wait_docker(timeout=60):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if run(["docker", "info"], timeout=15, check=False).returncode == 0:
            return True
        time.sleep(2)
    return False

def sync_parent(path):
    descriptor = os.open(str(path.parent), os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)

def write_candidate(data, mode, uid, gid):
    descriptor, temporary = tempfile.mkstemp(prefix="daemon.json.", dir=str(CONFIG.parent))
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, mode)
        os.chown(temporary, uid, gid)
        return temporary
    except Exception:
        if os.path.exists(temporary):
            os.unlink(temporary)
        raise

def pool_networks():
    networks = []
    for item in DESIRED:
        network = ipaddress.ip_network(item["base"], strict=True)
        size = item["size"]
        if network.version != 4 or not network.is_private or not isinstance(size, int):
            raise ValueError("address pool is invalid")
        if size < network.prefixlen or size > 30:
            raise ValueError("address pool size is invalid")
        networks.append(network)
    if any(left.overlaps(right) for index, left in enumerate(networks)
           for right in networks[index + 1:]):
        raise ValueError("address pools overlap")
    return networks

def unsafe_route_count(networks):
    docker_interfaces = {{"docker0"}}
    links = run(["docker", "network", "ls", "-q"], timeout=30).stdout.splitlines()
    if links:
        details = run(["docker", "network", "inspect", *links], timeout=60)
        for row in json.loads(details.stdout or "[]"):
            options = row.get("Options") if isinstance(row, dict) else None
            bridge = options.get("com.docker.network.bridge.name") if isinstance(options, dict) else None
            if isinstance(bridge, str) and bridge:
                docker_interfaces.add(bridge)
            network_id = row.get("Id") if isinstance(row, dict) else None
            if isinstance(network_id, str) and len(network_id) >= 12:
                docker_interfaces.add("br-" + network_id[:12])
    result = run(["ip", "-j", "route", "show", "table", "all"], timeout=30)
    routes = json.loads(result.stdout or "[]")
    unsafe = 0
    for row in routes:
        destination = row.get("dst")
        device = str(row.get("dev") or "")
        if not destination or destination == "default":
            continue
        try:
            route = ipaddress.ip_network(destination, strict=False)
        except ValueError:
            continue
        if route.version != 4 or not any(route.overlaps(pool) for pool in networks):
            continue
        if device in docker_interfaces:
            continue
        unsafe += 1
    return unsafe

def capacity_snapshot(networks):
    """Measure desired-pool IPAM usage without treating counts as capacity."""
    ids_result = run(["docker", "network", "ls", "--no-trunc", "-q"],
                     timeout=30, check=False)
    if ids_result.returncode != 0:
        return {{"status": "unavailable", "total_subnets": None,
                "allocated_subnets": None, "usable_subnets": None}}
    network_ids = [value.strip() for value in ids_result.stdout.splitlines()
                   if value.strip()]
    if len(network_ids) > 10000 or len(set(network_ids)) != len(network_ids):
        return {{"status": "partial", "total_subnets": None,
                "allocated_subnets": None, "usable_subnets": None}}
    rows = []
    if network_ids:
        inspected = run(["docker", "network", "inspect", *network_ids],
                        timeout=60, check=False)
        if inspected.returncode != 0:
            return {{"status": "unavailable", "total_subnets": None,
                    "allocated_subnets": None, "usable_subnets": None}}
        try:
            rows = json.loads(inspected.stdout or "[]")
        except (TypeError, ValueError):
            return {{"status": "partial", "total_subnets": None,
                    "allocated_subnets": None, "usable_subnets": None}}
        observed = [row.get("Id") if isinstance(row, dict) else None
                    for row in rows] if isinstance(rows, list) else []
        if (not isinstance(rows, list) or len(rows) != len(network_ids)
                or any(not isinstance(value, str) or not value for value in observed)
                or len(set(observed)) != len(observed)
                or set(observed) != set(network_ids)):
            return {{"status": "partial", "total_subnets": None,
                    "allocated_subnets": None, "usable_subnets": None}}
    allocations = set()
    unknown = False
    collision = False
    pool_specs = [(network, item["size"])
                  for network, item in zip(networks, DESIRED)]

    def units_for(subnet, pool, size):
        if not subnet.subnet_of(pool):
            return ()
        unit_size = 1 << (32 - size)
        first = (int(subnet.network_address) - int(pool.network_address)) // unit_size
        count = 1 << max(size - subnet.prefixlen, 0)
        return range(first, first + count)

    for row in rows:
        if not isinstance(row, dict) or row.get("Name") in {{"bridge", "host", "none"}}:
            continue
        ipam = row.get("IPAM") if isinstance(row.get("IPAM"), dict) else {{}}
        configs = ipam.get("Config") if isinstance(ipam.get("Config"), list) else None
        if not configs:
            unknown = True
            continue
        for config in configs:
            if not isinstance(config, dict) or not config.get("Subnet"):
                unknown = True
                continue
            try:
                subnet = ipaddress.ip_network(config.get("Subnet"), strict=False)
            except (TypeError, ValueError):
                unknown = True
                continue
            if subnet.version != 4:
                continue
            for index, (pool, size) in enumerate(pool_specs):
                for unit in units_for(subnet, pool, size):
                    key = (index, unit)
                    if key in allocations:
                        collision = True
                    allocations.add(key)
    if unknown or collision:
        return {{"status": "partial", "total_subnets": None,
                "allocated_subnets": None, "usable_subnets": None}}
    total = sum(1 << (size - pool.prefixlen) for pool, size in pool_specs)
    allocated = len(allocations)
    return {{"status": "complete", "total_subnets": total,
            "allocated_subnets": allocated, "usable_subnets": total - allocated}}

LOCK.parent.mkdir(parents=True, exist_ok=True)
lock_stream = LOCK.open("a+")
try:
    fcntl.flock(lock_stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    print(json.dumps({{"ok": False, "code": "docker_pool_busy", "status": "failed",
                      "message": "Docker pool transaction is busy"}}))
    raise SystemExit(2)

if RECOVER_INTERRUPTED:
    if isinstance(EXPECTED_RUNNING, bool) or not isinstance(EXPECTED_RUNNING, int) or not (1 <= EXPECTED_RUNNING <= 500):
        print(json.dumps({{"ok": False, "code": "docker_pool_recovery_evidence_missing",
                          "status": "failed", "message": "Expected running count is required"}}))
        raise SystemExit(2)
    if isinstance(EXPECTED_REMOVED, bool) or not isinstance(EXPECTED_REMOVED, int) or not (0 <= EXPECTED_REMOVED < EXPECTED_RUNNING):
        print(json.dumps({{"ok": False, "code": "docker_pool_recovery_evidence_missing",
                          "status": "failed", "message": "Expected removed count is invalid"}}))
        raise SystemExit(2)
    backups = sorted(CONFIG.parent.glob(CONFIG.name + ".bak-*"),
                     key=lambda path: path.stat().st_mtime, reverse=True)
    asserted_since = None
    if isinstance(RECOVERY_SINCE, str):
        try:
            asserted_since = datetime.datetime.strptime(
                RECOVERY_SINCE, "%Y-%m-%dT%H:%M:%SZ").replace(
                    tzinfo=datetime.timezone.utc).timestamp()
        except ValueError:
            asserted_since = None
    if backups and time.time() - backups[0].stat().st_mtime <= 3600:
        evidence_start = backups[0].stat().st_mtime
    else:
        evidence_start = asserted_since
    if evidence_start is None or not (0 <= time.time() - evidence_start <= 3600):
        print(json.dumps({{"ok": False, "code": "docker_pool_recovery_evidence_missing",
                          "status": "failed", "message": "Recent recovery evidence is unavailable"}}))
        raise SystemExit(2)
    since = max(0, int(evidence_start) - 5)
    # Container State timestamps persist across daemon restarts. The bounded
    # twenty-minute interval covers restart plus the interrupted recovery.
    # It ends before the listing: no member list was recorded, so an unrelated
    # start during a slow inspection must not fill a missing member's place. A
    # member that starts late still counts, because Docker keeps FinishedAt.
    until = min(int(time.time()) + 1, since + 1200)
    try:
        configured = json.loads(CONFIG.read_text()) if CONFIG.exists() else {{}}
    except Exception:
        configured = None
    if not isinstance(configured, dict):
        print(json.dumps({{"ok": False, "code": "docker_pool_recovery_evidence_missing",
                          "status": "failed", "message": "Interrupted rollback state is not proven"}}))
        raise SystemExit(2)
    all_ids = list(filter(None, run(["docker", "ps", "-aq"], timeout=30).stdout.splitlines()))
    rows = json.loads(run(["docker", "inspect", *all_ids], timeout=90).stdout) if all_ids else []
    evidence_ids = set()
    for row in rows:
        state = row.get("State") if isinstance(row, dict) else None
        container_id = row.get("Id") if isinstance(row, dict) else None
        if not isinstance(state, dict) or not isinstance(container_id, str):
            continue
        timestamps = []
        for key in ("StartedAt", "FinishedAt"):
            value = state.get(key)
            if not isinstance(value, str) or value.startswith("0001-"):
                continue
            try:
                timestamps.append(datetime.datetime.fromisoformat(
                    value.replace("Z", "+00:00")).timestamp())
            except ValueError:
                continue
        if any(since <= value <= until for value in timestamps):
            evidence_ids.add(container_id)
    if len(evidence_ids) + EXPECTED_REMOVED != EXPECTED_RUNNING:
        print(json.dumps({{"ok": False, "code": "docker_pool_recovery_evidence_mismatch",
                          "status": "failed", "message": "Restart event evidence does not match baseline",
                          "recovery_expected_count": EXPECTED_RUNNING,
                          "recovery_removed_count": EXPECTED_REMOVED,
                          "recovery_evidence_count": len(evidence_ids)}}))
        raise SystemExit(2)
    candidates = evidence_ids - running_ids()
    recovery_base = {{
        "ok": True, "status": "recovery_planned" if not APPLY else "recovery_complete",
        "requires_confirm": not APPLY, "recovery_candidate_count": len(candidates),
        "recovery_window_seconds": until - since,
        "recovery_expected_count": EXPECTED_RUNNING,
        "recovery_removed_count": EXPECTED_REMOVED,
        "recovery_evidence_count": len(evidence_ids),
    }}
    if not APPLY:
        print(json.dumps(recovery_base, sort_keys=True))
        raise SystemExit(0)
    missing = recover(candidates)
    recovery_base.update({{"requires_confirm": False,
                           "containers_restored": len(candidates) - missing,
                           "containers_missing": missing,
                           "ok": missing == 0,
                           "status": "recovery_complete" if missing == 0 else "failed"}})
    if missing:
        recovery_base.update({{"code": "docker_pool_recovery_failed",
                              "message": "Interrupted transaction recovery was incomplete"}})
    print(json.dumps(recovery_base, sort_keys=True))
    raise SystemExit(0 if missing == 0 else 3)

try:
    networks = pool_networks()
    route_overlap_count = unsafe_route_count(networks)
except Exception:
    print(json.dumps({{"ok": False, "code": "docker_pool_preflight_failed",
                      "status": "failed", "message": "Docker pool preflight failed"}}))
    raise SystemExit(2)

before = running_ids()
network_count = len(list(filter(None, run(
    ["docker", "network", "ls", "--filter", "type=custom", "-q"], timeout=30
).stdout.splitlines())))
restart_policies, other_running, current_plan_digest = observe(before)
had_config = CONFIG.exists()
initial_bytes = CONFIG.read_bytes() if had_config else b""
initial_digest = hashlib.sha256(initial_bytes).hexdigest()
initial_stat = CONFIG.stat() if had_config else None
try:
    current = json.loads(initial_bytes.decode()) if had_config else {{}}
    if not isinstance(current, dict):
        raise ValueError("daemon config must be an object")
except Exception:
    print(json.dumps({{"ok": False, "code": "docker_pool_config_invalid",
                      "status": "failed",
                      "message": "Docker daemon configuration is invalid"}}))
    raise SystemExit(2)
current_pools = current.get("default-address-pools")
current_pools_json = json.dumps(current_pools, sort_keys=True, separators=(",", ":"))
capacity = capacity_snapshot(networks)
base = {{
    "ok": True, "status": "planned" if not APPLY else "unchanged",
    "current_pools_configured": "default-address-pools" in current,
    "current_pool_count": len(current_pools) if isinstance(current_pools, list) else 0,
    "current_pools_digest": "sha256:" + hashlib.sha256(current_pools_json.encode()).hexdigest(),
    "desired_pools": DESIRED,
    "network_count": network_count, "running_container_count": len(before),
    "restart_policy_none_count": sum(value == "no" for value in restart_policies),
    "subnet_capacity": capacity["usable_subnets"],
    "subnet_capacity_total": capacity["total_subnets"],
    "subnet_capacity_allocated": capacity["allocated_subnets"],
    "subnet_capacity_status": capacity["status"],
    "requires_confirm": not APPLY,
    "restart_required": current_pools != DESIRED,
    "route_overlap_count": route_overlap_count,
    "apply_safe": route_overlap_count == 0,
    "other_running_containers": other_running,
    "plan_digest": current_plan_digest,
}}
if APPLY and PLAN_DIGEST != current_plan_digest:
    print(json.dumps({{"ok": False, "code": "docker_pool_plan_changed",
                      "status": "failed",
                      "message": "Hosted targets or running containers changed since the plan",
                      "plan_digest": current_plan_digest,
                      "other_running_containers": other_running}}))
    raise SystemExit(2)
if not APPLY or current_pools == DESIRED:
    print(json.dumps(base, sort_keys=True))
    raise SystemExit(0)
if route_overlap_count:
    print(json.dumps({{"ok": False, "code": "docker_pool_route_overlap",
                      "status": "failed", "message": "Docker pool overlaps host routes",
                      "route_overlap_count": route_overlap_count}}))
    raise SystemExit(2)

stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
backup = CONFIG.with_name(CONFIG.name + ".bak-" + stamp)
mode = (initial_stat.st_mode & 0o777) if initial_stat else 0o600
uid = initial_stat.st_uid if initial_stat else 0
gid = initial_stat.st_gid if initial_stat else 0
restart_attempted = False
config_replaced = False
failure_stage = "backup_config"
try:
    if had_config:
        backup_tmp = write_candidate(initial_bytes, mode, uid, gid)
        os.replace(backup_tmp, backup)
        sync_parent(backup)
    failure_stage = "write_config"
    updated = dict(current)
    updated["default-address-pools"] = DESIRED
    CONFIG.parent.mkdir(parents=True, exist_ok=True)
    encoded = (json.dumps(updated, indent=2, sort_keys=True) + "\\n").encode()
    temporary = write_candidate(encoded, mode, uid, gid)
    try:
        failure_stage = "validate_config"
        run(["dockerd", "--validate", "--config-file", temporary], timeout=30)
        # Re-observe just before activation: a container started since the
        # first check changes what the restart affects (FR-011). Docker has no
        # start fence, so a start inside the activate/restart gap is the
        # documented residual window; recovery still covers the latest set.
        failure_stage = "recheck_plan"
        latest = running_ids()
        _, latest_other, latest_digest = observe(latest)
        if latest_digest != PLAN_DIGEST:
            raise PlanChanged(latest_digest, latest_other)
        before = before | latest
        # The config comparison stays immediately before replacement.
        current_bytes = CONFIG.read_bytes() if CONFIG.exists() else b""
        if hashlib.sha256(current_bytes).hexdigest() != initial_digest:
            raise RuntimeError("daemon configuration changed concurrently")
        failure_stage = "activate_config"
        os.replace(temporary, CONFIG)
        config_replaced = True
        sync_parent(CONFIG)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    restart_attempted = True
    failure_stage = "restart_docker"
    run(["systemctl", "restart", "docker"], timeout=120)
    failure_stage = "wait_for_docker"
    if not wait_docker():
        raise RuntimeError("docker did not become ready")
    failure_stage = "recover_containers"
    missing_after_recovery = recover(before)
    if missing_after_recovery:
        raise RuntimeError("previously running containers did not recover")
except PlanChanged as changed:
    if had_config and backup.exists():
        backup.unlink()
    print(json.dumps({{"ok": False, "code": "docker_pool_plan_changed",
                      "status": "failed",
                      "message": "Hosted targets or running containers changed since the plan",
                      "plan_digest": changed.digest,
                      "other_running_containers": changed.other}}))
    raise SystemExit(2)
except Exception:
    rollback_missing = len(before)
    rollback_succeeded = not config_replaced
    rollback_error = False
    try:
        if config_replaced:
            if had_config:
                restored = write_candidate(initial_bytes, mode, uid, gid)
                try:
                    os.replace(restored, CONFIG)
                    sync_parent(CONFIG)
                finally:
                    if os.path.exists(restored):
                        os.unlink(restored)
            else:
                CONFIG.unlink(missing_ok=True)
                sync_parent(CONFIG)
        if restart_attempted and config_replaced:
            restarted = run(["systemctl", "restart", "docker"], timeout=120, check=False)
            if restarted.returncode == 0 and wait_docker():
                try:
                    rollback_missing = recover(before)
                except Exception:
                    rollback_error = True
            else:
                rollback_error = True
        elif not restart_attempted:
            try:
                rollback_missing = len(before - running_ids())
            except Exception:
                rollback_error = True
        restored_bytes = CONFIG.read_bytes() if CONFIG.exists() else b""
        rollback_succeeded = (not rollback_error and rollback_missing == 0 and
                              hashlib.sha256(restored_bytes).hexdigest() == initial_digest)
    except Exception:
        rollback_error = True
    finally:
        print(json.dumps({{"ok": False, "code": "docker_pool_apply_failed",
                          "status": "failed",
                          "message": "Docker pool update failed during " + failure_stage,
                          "rollback_attempted": True,
                          "rollback_succeeded": rollback_succeeded,
                          "containers_missing": rollback_missing}}))
    raise SystemExit(3)

digest = hashlib.sha256(CONFIG.read_bytes()).hexdigest()
print(json.dumps({{**base, "ok": missing_after_recovery == 0,
                  "status": "complete" if missing_after_recovery == 0 else "degraded",
                  "requires_confirm": False, "restart_performed": True,
                  "containers_restored": len(before) - missing_after_recovery,
                  "containers_missing": missing_after_recovery,
                  "backup_created": had_config,
                  "config_digest": "sha256:" + digest}}, sort_keys=True))
raise SystemExit(0 if missing_after_recovery == 0 else 4)
'''


def remote_docker_pool(remote: dict, *, confirm: bool = False,
                       recover_interrupted: bool = False,
                       expected_running: int | None = None,
                       expected_removed: int = 0,
                       recovery_since: str | None = None,
                       hosted=(), plan_digest: str | None = None,
                       remote_name: str | None = None,
                       timeout: int = 900) -> dict:
    """Plan or apply the fixed Docker address-pool transaction on one remote.

    A confirmed apply must carry the ``plan_digest`` its plan reported
    (spec 063 FR-011); interrupted recovery restores a recorded plan and is
    digest-free.
    """
    import base64
    if confirm and not recover_interrupted and (
            not isinstance(plan_digest, str) or not _PLAN_DIGEST_RE.fullmatch(plan_digest)):
        raise ValueError("docker_pool_plan_digest_required")
    hosted = sorted([str(target), str(project)] for target, project in hosted)
    program = base64.b64encode(
        _remote_docker_pool_program(
            confirm=confirm, recover_interrupted=recover_interrupted,
            expected_running=expected_running,
            expected_removed=expected_removed,
            recovery_since=recovery_since, hosted=hosted,
            plan_digest=plan_digest if confirm and not recover_interrupted else None,
        ).encode()).decode()
    command = (
        "sudo -n python3 -c " + shlex.quote(
            "import base64;exec(base64.b64decode(" + repr(program) + "))")
    )
    try:
        result = ssh_run(remote, command, timeout=timeout)
    except subprocess.TimeoutExpired:
        # ``TimeoutExpired`` carries the full argv, which includes the
        # base64-encoded transaction program.  Never let that command leak via
        # a user-facing error; the remote operation's outcome is unknown and
        # must be inspected before any replay.
        raise RuntimeError(
            "remote Docker pool operation timed out; outcome is unknown"
        ) from None
    output = (result.stdout or "").strip()
    try:
        payload = json.loads(output)
    except (TypeError, ValueError) as exc:
        raise RuntimeError("remote Docker pool operation returned invalid output") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("ok"), bool):
        raise RuntimeError("remote Docker pool operation returned an invalid envelope")
    allowed = {
        "ok", "status", "code", "message", "current_pools_configured",
        "current_pool_count", "current_pools_digest", "desired_pools",
        "network_count", "running_container_count", "restart_policy_none_count",
        "subnet_capacity", "subnet_capacity_total", "subnet_capacity_allocated",
        "subnet_capacity_status", "requires_confirm", "restart_required",
        "restart_performed", "containers_restored", "containers_missing",
        "backup_created", "config_digest", "rollback_attempted",
        "rollback_succeeded", "route_overlap_count", "apply_safe",
        "recovery_candidate_count", "recovery_window_seconds",
        "recovery_expected_count", "recovery_evidence_count",
        "recovery_removed_count", "other_running_containers", "plan_digest",
    }
    if set(payload) - allowed:
        raise RuntimeError("remote Docker pool operation returned unexpected fields")
    status = payload.get("status")
    if status not in {"planned", "unchanged", "complete", "degraded", "failed",
                      "recovery_planned", "recovery_complete", "recovery_failed"}:
        raise RuntimeError("remote Docker pool operation returned an invalid status")
    code = payload.get("code")
    known_errors = {
        "docker_pool_config_invalid": "Docker daemon configuration is invalid",
        "docker_pool_apply_failed": "Docker pool update failed",
        "docker_pool_busy": "Docker pool transaction is busy",
        "docker_pool_preflight_failed": "Docker pool preflight failed",
        "docker_pool_route_overlap": "Docker pool overlaps host routes",
        "docker_pool_recovery_evidence_missing": "Recent recovery evidence is unavailable",
        "docker_pool_recovery_evidence_mismatch": "Restart event evidence does not match baseline",
        "docker_pool_recovery_failed": "Interrupted transaction recovery was incomplete",
        "docker_pool_plan_changed": ("Hosted targets or running containers changed since "
                                     "the plan; re-run the plan and confirm its new digest"),
    }
    if payload["ok"] is False:
        if code not in known_errors:
            raise RuntimeError("remote Docker pool operation returned an unknown error")
        payload["message"] = known_errors[code]
    elif code is not None or payload.get("message") is not None:
        raise RuntimeError("remote Docker pool operation returned an invalid success envelope")
    required_by_status = {
        "planned": {
            "ok", "status", "current_pools_configured", "current_pool_count",
            "current_pools_digest", "desired_pools", "network_count",
            "running_container_count", "restart_policy_none_count",
            "subnet_capacity", "subnet_capacity_total", "subnet_capacity_allocated",
            "subnet_capacity_status", "requires_confirm", "restart_required",
            "route_overlap_count", "apply_safe", "other_running_containers",
            "plan_digest",
        },
        "unchanged": {
            "ok", "status", "current_pools_configured", "current_pool_count",
            "current_pools_digest", "desired_pools", "network_count",
            "running_container_count", "restart_policy_none_count",
            "subnet_capacity", "subnet_capacity_total", "subnet_capacity_allocated",
            "subnet_capacity_status", "requires_confirm", "restart_required",
            "route_overlap_count", "apply_safe", "other_running_containers",
            "plan_digest",
        },
        "complete": {
            "ok", "status", "current_pools_configured", "current_pool_count",
            "current_pools_digest", "desired_pools", "network_count",
            "running_container_count", "restart_policy_none_count",
            "subnet_capacity", "subnet_capacity_total", "subnet_capacity_allocated",
            "subnet_capacity_status", "requires_confirm", "restart_required",
            "route_overlap_count", "apply_safe", "other_running_containers",
            "plan_digest", "restart_performed",
            "containers_restored", "containers_missing", "backup_created",
            "config_digest",
        },
        "recovery_planned": {
            "ok", "status", "requires_confirm", "recovery_candidate_count",
            "recovery_window_seconds", "recovery_expected_count",
            "recovery_evidence_count", "recovery_removed_count",
        },
        "recovery_complete": {
            "ok", "status", "requires_confirm", "recovery_candidate_count",
            "recovery_window_seconds", "recovery_expected_count",
            "recovery_evidence_count", "recovery_removed_count",
            "containers_restored", "containers_missing",
        },
    }
    if payload["ok"]:
        if status not in required_by_status or not required_by_status[status].issubset(payload):
            raise RuntimeError("remote Docker pool operation returned incomplete evidence")
        if result.returncode != 0:
            raise RuntimeError("remote Docker pool operation failed without a safe error")
        if status == "planned" and payload.get("requires_confirm") is not True:
            raise RuntimeError("remote Docker pool plan omitted confirmation gate")
        if status == "recovery_planned" and payload.get("requires_confirm") is not True:
            raise RuntimeError("remote Docker recovery plan omitted confirmation gate")
        if status == "unchanged" and payload.get("restart_required") is not False:
            raise RuntimeError("remote Docker pool unchanged receipt is inconsistent")
        if status == "complete" and (
                payload.get("restart_performed") is not True or
                payload.get("containers_missing") != 0):
            raise RuntimeError("remote Docker pool completion receipt is inconsistent")
        if status == "recovery_complete" and payload.get("containers_missing") != 0:
            raise RuntimeError("remote Docker pool recovery receipt is inconsistent")
        if status == "recovery_complete" and payload.get("requires_confirm") is not False:
            raise RuntimeError("remote Docker pool recovery receipt is inconsistent")
    else:
        expected_exit = {
            "docker_pool_config_invalid": 2,
            "docker_pool_busy": 2,
            "docker_pool_preflight_failed": 2,
            "docker_pool_route_overlap": 2,
            "docker_pool_recovery_evidence_missing": 2,
            "docker_pool_recovery_evidence_mismatch": 2,
            "docker_pool_recovery_failed": 3,
            "docker_pool_apply_failed": 3,
            "docker_pool_plan_changed": 2,
        }[code]
        if result.returncode != expected_exit or status != "failed":
            raise RuntimeError("remote Docker pool error receipt is inconsistent")
        failure_required = {"ok", "status", "code", "message"}
        if code == "docker_pool_route_overlap":
            failure_required.add("route_overlap_count")
        if code == "docker_pool_recovery_evidence_mismatch":
            failure_required.update({"recovery_expected_count", "recovery_evidence_count"})
        if code == "docker_pool_apply_failed":
            failure_required.update({"rollback_attempted", "rollback_succeeded",
                                     "containers_missing"})
        if code == "docker_pool_plan_changed":
            failure_required.update({"plan_digest", "other_running_containers"})
        if code == "docker_pool_recovery_failed":
            failure_required.update({"recovery_candidate_count", "recovery_window_seconds",
                                     "containers_restored", "containers_missing"})
        if not failure_required.issubset(payload):
            raise RuntimeError("remote Docker pool error omitted required evidence")
    if "desired_pools" in payload and payload["desired_pools"] != list(REMOTE_DOCKER_ADDRESS_POOLS):
        raise RuntimeError("remote Docker pool operation returned unexpected desired pools")
    for field in ("network_count", "running_container_count", "restart_policy_none_count",
                  "subnet_capacity", "subnet_capacity_total", "subnet_capacity_allocated",
                  "current_pool_count", "containers_restored",
                  "containers_missing", "route_overlap_count",
                  "recovery_candidate_count", "recovery_window_seconds",
                  "recovery_expected_count", "recovery_evidence_count",
                  "recovery_removed_count", "other_running_containers"):
        value = payload.get(field)
        if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < 0):
            raise RuntimeError("remote Docker pool operation returned invalid counts")
    capacity_status = payload.get("subnet_capacity_status")
    if capacity_status is not None and capacity_status not in {"complete", "partial", "unavailable"}:
        raise RuntimeError("remote Docker pool operation returned invalid capacity status")
    if capacity_status == "complete":
        if not all(isinstance(payload.get(field), int) and not isinstance(payload.get(field), bool)
                   and payload.get(field) >= 0 for field in (
                       "subnet_capacity", "subnet_capacity_total", "subnet_capacity_allocated")):
            raise RuntimeError("remote Docker pool operation returned incomplete capacity evidence")
        if payload["subnet_capacity"] != (
                payload["subnet_capacity_total"] - payload["subnet_capacity_allocated"]):
            raise RuntimeError("remote Docker pool operation returned inconsistent capacity evidence")
    elif capacity_status in {"partial", "unavailable"} and payload.get("subnet_capacity") is not None:
        raise RuntimeError("remote Docker pool operation returned unsafe partial capacity")
    if payload.get("recovery_window_seconds", 0) > 1200:
        raise RuntimeError("remote Docker pool recovery window is unbounded")
    if payload["ok"] and payload.get("recovery_evidence_count") is not None and (
            payload.get("recovery_evidence_count") + payload.get("recovery_removed_count", 0) !=
            payload.get("recovery_expected_count")):
        raise RuntimeError("remote Docker pool recovery evidence is inconsistent")
    if payload.get("containers_restored") is not None and payload.get("recovery_candidate_count") is not None and (
            payload["containers_restored"] + payload.get("containers_missing", 0) !=
            payload["recovery_candidate_count"]):
        raise RuntimeError("remote Docker pool recovery counts are inconsistent")
    for field in ("current_pools_configured", "requires_confirm", "restart_required",
                  "restart_performed", "backup_created", "rollback_attempted",
                  "rollback_succeeded", "apply_safe"):
        value = payload.get(field)
        if value is not None and not isinstance(value, bool):
            raise RuntimeError("remote Docker pool operation returned invalid flags")
    for field in ("current_pools_digest", "config_digest"):
        value = payload.get(field)
        if value is not None and not re.fullmatch(r"sha256:[0-9a-f]{64}", value):
            raise RuntimeError("remote Docker pool operation returned an invalid digest")
    # Present digest evidence is never null: a plan without it cannot be confirmed.
    if "plan_digest" in payload and (
            not isinstance(payload["plan_digest"], str)
            or not _PLAN_DIGEST_RE.fullmatch(payload["plan_digest"])):
        raise RuntimeError("remote Docker pool operation returned an invalid plan digest")
    if "other_running_containers" in payload and (
            isinstance(payload["other_running_containers"], bool)
            or not isinstance(payload["other_running_containers"], int)):
        raise RuntimeError("remote Docker pool operation returned invalid counts")
    if "plan_digest" in payload:
        payload["hosted_targets"] = [target for target, _ in hosted]
        payload["no_restart_alternative"] = (
            f"./sb remote network-range propose {remote_name or 'REMOTE_NAME'} --json, "
            "then run the network-range assign command it prints (no daemon restart)")
    return payload


def remote_domain_inventory(remote: dict, *, timeout: int = 60) -> dict:
    """Return a bounded, secret-free domain inventory for one registered host."""
    import base64
    runtime_root = str(PurePosixPath(remote_sb_path(remote)).parents[1])
    program = f'''import json, pathlib, re, urllib.parse
ROOT = pathlib.Path({runtime_root!r})
rows = {{}}
def add(domain, owner, source, status=None):
    if not isinstance(domain, str): return
    domain = domain.strip().lower().rstrip(".")
    if domain.startswith("*."): domain = domain[2:]
    if domain == "localhost" or not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", domain): return
    try:
        import ipaddress
        ipaddress.ip_address(domain)
        return
    except ValueError:
        pass
    item = rows.setdefault(domain, {{"domain": domain, "owners": set(), "sources": set(), "statuses": set()}})
    if isinstance(owner, str) and owner: item["owners"].add(owner[:120])
    item["sources"].add(source)
    if isinstance(status, str) and status: item["statuses"].add(status[:40])
registry = ROOT / "runtime" / "registry.json"
try:
    data = json.loads(registry.read_text())
except Exception:
    data = {{}}
instances = data.get("instances") if isinstance(data, dict) else {{}}
if isinstance(instances, dict):
    for key, record in instances.items():
        if not isinstance(record, dict): continue
        owner = record.get("instance") or key
        add(record.get("domain"), owner, "instance_registry", record.get("status"))
        url = record.get("url")
        if isinstance(url, str):
            try: add(urllib.parse.urlsplit(url).hostname, owner, "instance_registry", record.get("status"))
            except ValueError: pass
caddy = pathlib.Path("/etc/caddy/conf.d")
if caddy.is_dir():
    for path in caddy.glob("sandbox-*.caddy"):
        owner = path.stem[:120]
        try: text = path.read_text()
        except Exception: continue
        depth = 0
        for line in text.splitlines():
            if depth == 0:
                match = re.match(r"^\\s*(?:https?://)?(\\*\\.)?([a-zA-Z0-9.-]+)(?::\\d+)?(?:,|\\s*\\{{)", line)
                if match: add(match.group(2), owner, "caddy_route", "configured")
            depth += line.count("{{") - line.count("}}")
            depth = max(depth, 0)
output = []
for domain in sorted(rows):
    item = rows[domain]
    output.append({{"domain": domain, "owners": sorted(item["owners"]),
                   "sources": sorted(item["sources"]), "statuses": sorted(item["statuses"])}})
print(json.dumps({{"ok": True, "domains": output, "count": len(output)}}, sort_keys=True))
'''
    encoded = base64.b64encode(program.encode()).decode()
    command = "sudo -n python3 -c " + shlex.quote(
        "import base64;exec(base64.b64decode(" + repr(encoded) + "))")
    result = ssh_run(remote, command, timeout=timeout)
    try:
        payload = json.loads((result.stdout or "").strip())
    except (TypeError, ValueError) as exc:
        raise RuntimeError("remote domain inventory returned invalid output") from exc
    if result.returncode != 0 or not isinstance(payload, dict) or payload.get("ok") is not True:
        raise RuntimeError("remote domain inventory failed")
    if set(payload) != {"ok", "domains", "count"} or not isinstance(payload["domains"], list):
        raise RuntimeError("remote domain inventory returned an invalid envelope")
    if payload["count"] != len(payload["domains"]) or payload["count"] > 1000:
        raise RuntimeError("remote domain inventory returned an invalid count")
    for item in payload["domains"]:
        if not isinstance(item, dict) or set(item) != {"domain", "owners", "sources", "statuses"}:
            raise RuntimeError("remote domain inventory returned an invalid record")
        if not isinstance(item["domain"], str) or not re.fullmatch(
                r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", item["domain"]):
            raise RuntimeError("remote domain inventory returned an invalid domain")
        if not all(isinstance(item[field], list) and all(isinstance(value, str) for value in item[field])
                   for field in ("owners", "sources", "statuses")):
            raise RuntimeError("remote domain inventory returned invalid metadata")
    return payload


def verify_remote(remote: dict, *, name: str | None = None, timeout: int = 10) -> dict:
    """Perform the supported authenticated, secret-safe remote probe.

    Only the recorded control transport is used.  The bearer token remains in
    the in-memory request header and is never included in the returned
    envelope, exception text, or a subprocess argument.  This helper is
    intentionally read-only and bounded so a CLI/MCP adapter can surface the
    same evidence without opening an SSH shell.
    """
    if not isinstance(remote, dict):
        raise ValueError("remote verification target is invalid")
    base = remote.get("control_url")
    if not isinstance(base, str) or not base.strip():
        raise RuntimeError("auth_verification_unavailable: control endpoint is unavailable")
    auth = control_auth_headers(remote)
    if auth is None:
        raise RuntimeError("auth_verification_unavailable: stored authentication is unavailable")
    parsed = urlsplit(base.strip())
    if (parsed.scheme not in {"https", "http"} or not parsed.hostname
            or parsed.username is not None or parsed.password is not None):
        raise RuntimeError("auth_verification_unavailable: control endpoint is invalid")
    try:
        port = parsed.port
    except ValueError as exc:
        raise RuntimeError("auth_verification_unavailable: control endpoint is invalid") from exc
    endpoint = urlunsplit((parsed.scheme, parsed.netloc, parsed.path.rstrip("/") + "/mcp", "", ""))
    request = urllib.request.Request(
        endpoint,
        method="GET",
        headers={**auth, "Accept": "application/json, text/event-stream"},
    )
    started = time.monotonic()
    status = None
    authenticated = False
    try:
        with _control_urlopen(remote, request, timeout=timeout) as response:
            status = int(response.status)
            authenticated = status in {200, 204, 400, 405, 406}
    except urllib.error.HTTPError as exc:
        status = int(exc.code)
        authenticated = status in {200, 204, 400, 405, 406}
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RuntimeError("remote_auth_failed: authenticated control probe was unavailable"
                           + _dns_detail(exc))
    elapsed = min(max(time.monotonic() - started, 0.0), float(timeout))
    service = remote.get("mcp_service") if isinstance(remote.get("mcp_service"), dict) else {}
    revision = service.get("runtime_revision") if isinstance(service.get("runtime_revision"), str) else None
    safe_endpoint = {"scheme": parsed.scheme, "host": parsed.hostname}
    if port is not None:
        safe_endpoint["port"] = port
    return {
        "ok": authenticated,
        "remote": name,
        "authenticated": authenticated,
        "endpoint": safe_endpoint,
        "revision": revision,
        "status": status,
        "elapsed_seconds": elapsed,
        "error": None if authenticated else "remote_auth_failed",
    }


def _runtime_compatibility_fields(local_revision, installed_revision, declared,
                                  *, determinate: bool) -> dict:
    """Spec 061: report both protocol declarations and the one verdict.

    ``declared`` is the probe's ``remote_protocol`` value: ``spoken:oldest``,
    ``none`` for a unit written before declarations, or ``invalid``.
    """
    from sandbox.remote_runtime.protocol import local_protocol, parse_protocol
    from sandbox.remote_runtime.verdict import compatibility, strict_requested

    installed_protocol = parse_protocol(declared)
    if declared not in (None, "none") and installed_protocol is None:
        determinate = False
    verdict = compatibility(
        local_revision=local_revision, installed_revision=installed_revision,
        installed_protocol=installed_protocol, determinate=determinate,
        strict=strict_requested())
    return {
        "control_protocol": {
            "local": local_protocol().as_mapping(),
            "installed": installed_protocol.as_mapping() if installed_protocol else None,
        },
        "compatibility": verdict.as_mapping(),
    }


_REMOTE_SOURCE_RECEIPT = "$HOME/sandbox/runtime/source-revision.json"


def _owner_origin_command(remote: dict, record: dict) -> str:
    """Shell that replaces this host's owner origin record (Fix 5).

    Best effort, like the source receipt: the old record is always removed,
    and a new one is written only when the controller's name for the remote
    and its front door are known. ``sb host ... --here`` refuses without it.
    """
    from sandbox.hosting import owner_origin
    from sandbox.hosting.front_door import FrontDoorError, front_door_mode
    target = "$HOME/sandbox/runtime/" + owner_origin.FILENAME
    remove = f"rm -f -- \"{target}\" || true; "
    try:
        body = owner_origin.payload(
            remote.get("_remote_name"), front_door_mode(remote), int(record["port"]),
            record["ownership_marker"], record["runtime_revision"])
    except (FrontDoorError, ValueError, TypeError, KeyError):
        return remove
    text = json.dumps(body, sort_keys=True, separators=(",", ":"))
    return (
        remove + "{ origin_dir=$HOME/sandbox/runtime; mkdir -p \"$origin_dir\" && "
        "origin_tmp=$(mktemp \"$origin_dir/.owner-origin.XXXXXX\") && "
        f"printf '%s\\n' {shlex.quote(text)} > \"$origin_tmp\" && "
        "chmod 600 \"$origin_tmp\" && "
        f"mv \"$origin_tmp\" \"{target}\"; "
        "} || rm -f -- \"${origin_tmp:-}\" || true; "
    )


def _record_controller_hint(remote: dict, revision, source: str) -> None:
    """Record a remote's installed source revision for controller auto-update.

    Best effort and local only: uses this module's ``RUNTIME_DIR`` binding so
    tests that relocate it keep the machine's real state untouched.
    """
    name = remote.get("_remote_name") if isinstance(remote, dict) else None
    if not isinstance(name, str) or not isinstance(revision, str):
        return
    try:
        from sandbox.controller_update import state as controller_update_state
        controller_update_state.record_hint(
            name, revision, source, path=controller_update_state.default_path(RUNTIME_DIR))
    except Exception:
        pass


def remote_runtime_status_for_operation(remote: dict, *, purpose: str | None = None,
                                      timeout_seconds=None) -> dict:
    """The service status a remote effect is gated on (spec 061).

    Identical to :func:`remote_mcp_service_status` unless strict mode is
    requested (``--strict-runtime`` or ``SANDBOX_STRICT_RUNTIME=1``); then the
    exact revision is required and this checkout's pin is registered or
    renewed on the remote before the caller acts.
    """
    from sandbox.remote_runtime.verdict import strict_requested

    deadline = time.monotonic() + timeout_seconds if timeout_seconds is not None else None
    def remaining():
        value = deadline - time.monotonic()
        if value <= 0:
            raise TimeoutError('runtime compatibility observation budget expired')
        return value
    def observe():
        return (remote_mcp_service_status(remote, _refresh_revision_cache=False) if timeout_seconds is None
                else remote_mcp_service_status(remote, timeout_seconds=remaining(), _refresh_revision_cache=False))
    status = observe()
    if not strict_requested():
        return status
    from sandbox.core._paths import ROOT
    from sandbox.remote_runtime.pins import PinStore, purpose_for, strict_gate
    command = " ".join(["sb", *[arg for arg in sys.argv[1:3] if not arg.startswith("-")]])
    kwargs = {}
    if deadline is not None:
        def bounded_ssh(selected, command, *, timeout):
            return ssh_run(selected, command, timeout=min(timeout, remaining()))
        kwargs['store'] = PinStore(remote, ssh_run=bounded_ssh)
    return strict_gate(remote, status, purpose=purpose or purpose_for(command, str(ROOT)),
                       recheck=observe, **kwargs)


def _runtime_mismatch_text(remote: dict, controller: str) -> str:
    """Why the installed runtime refused, from one read-only live observation."""
    from sandbox.resources.runtime_mismatch import mismatch_message
    try:
        status = remote_mcp_service_status(remote, timeout_seconds=10, _refresh_revision_cache=False)
    except Exception:  # noqa: BLE001 - remote detail is never forwarded
        status = None
    return mismatch_message(status, remote.get("_remote_name"), controller=controller)


def remote_mcp_service_status(remote: dict, *, timeout_seconds: float = 18,
                              _refresh_revision_cache: bool = True) -> dict:
    """Keep live Tailnet admission distinct from SSH unit/credential metadata."""
    from sandbox.remote_runtime.join_adoption import joined
    if not joined(remote):
        return _remote_mcp_service_status_via_ssh(remote, timeout_seconds=timeout_seconds)
    from sandbox.remote_runtime.join_identity import discover_join_identity
    from sandbox.resources.host_memory.remote import RemoteProtocolError
    deadline = time.monotonic() + timeout_seconds
    admission = {'state': 'unavailable', 'method': 'tailnet', 'code': 'joined_metadata_unavailable'}
    def request(selected, payload):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError('control observation budget expired')
        return remote_host_memory_request(selected, payload, timeout_seconds=min(5, remaining))
    try:
        discover_join_identity(remote.get('_remote_name') or 'joined', remote, request,
                               budget_seconds=min(5, timeout_seconds),
                               allow_revision_cache=not _refresh_revision_cache)
        admission = {'state': 'admitted', 'method': 'tailnet', 'code': None}
    except RemoteProtocolError as exc:
        if (exc.code != 'remote_runtime_revision_mismatch'
                or not remote.get('_remote_name')):
            raise
        from sandbox.remote_runtime.join_revision import reconnect_join_record
        available = deadline - time.monotonic()
        if available <= 0:
            raise RemoteProtocolError('remote_budget_exhausted', 'service revision observation exhausted its budget')
        try:
            remote = reconnect_join_record(remote['_remote_name'], remote,
                budget_seconds=available)
        except RemoteProtocolError as mismatch:
            if mismatch.code != 'remote_runtime_revision_mismatch':
                raise
            # The runtime does not serve this controller, which is what this
            # read must report. Same marker and machine checks; the live
            # revision is used for this answer only and never registered.
            evidence = discover_join_identity(remote['_remote_name'], remote, request,
                budget_seconds=min(5, max(0.1, deadline - time.monotonic())), allow_revision_cache=True)
            remote = {**remote, 'mcp_service': evidence['mcp_service']}
        admission = {'state': 'admitted', 'method': 'tailnet', 'code': None}
    except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
        if 'HTTP 401' in str(exc) or 'HTTP 403' in str(exc):
            admission = {'state': 'denied', 'method': 'tailnet', 'code': 'remote_access_denied'}
    remaining = max(0, deadline - time.monotonic())
    status = _remote_mcp_service_status_via_ssh(remote, timeout_seconds=remaining)
    status['control_admission'] = admission
    status.setdefault('ssh_access', {'state': 'unavailable', 'transport': 'tailscale'})
    status['authenticated'] = True if admission['state'] == 'admitted' else (False if admission['state'] == 'denied' else None)
    status['auth_state'] = {'admitted': 'ok', 'denied': 'failed', 'unavailable': 'unknown'}[admission['state']]
    return status


def _remote_mcp_service_status_via_ssh(remote: dict, *, timeout_seconds: float = 18,
                                    metadata_only: bool = False) -> dict:
    """Read only the selected Sandbox unit state; never inspect generic argv."""
    from sandbox.remote_runtime import tailnet_ssh
    record = dict(remote.get("mcp_service") or {})
    expected = record.get("service_name") == REMOTE_MCP_SERVICE
    marker = record.get("ownership_marker") if isinstance(record.get("ownership_marker"), str) else ""
    revision = record.get("runtime_revision") if isinstance(record.get("runtime_revision"), str) else ""
    bind = record.get("bind") if isinstance(record.get("bind"), str) else ""
    port = record.get("port") if isinstance(record.get("port"), int) else 0
    local_revision = _remote_mcp_runtime_revision()
    local_revision_valid = _REMOTE_MCP_REVISION_RE.fullmatch(local_revision) is not None
    ssh_admission = 'unavailable'

    def unavailable(error: str) -> dict:
        return {
            **({'ssh_access': {'state': ssh_admission, 'transport': 'tailscale'}}
               if remote.get('control_transport') == 'tailscale' else {}),
            "installed": False, "enabled": False, "active": False,
            "linger": False, "ownership": "unknown",
            "service_name": REMOTE_MCP_SERVICE if expected else None,
            "pid_present": False, "pid_ownership": "unknown",
            "listener_expected": False, "authenticated": False,
            "listener_state": "unknown", "auth_state": "unknown",
            "legacy_pidfile": "unknown",
            "local_runtime_revision": local_revision if local_revision_valid else None,
            "installed_runtime_revision": None,
            "installed_source_revision": None,
            "runtime_revision_state": "unavailable" if local_revision_valid else "unknown",
            **_runtime_compatibility_fields(
                local_revision if local_revision_valid else None, None, None,
                determinate=False),
            "bind": record.get("bind"), "port": record.get("port"),
            "probe_state": "unavailable", "probe_error": error,
        }

    marker_probe = (
        f"if test -f $HOME/.config/systemd/user/{REMOTE_MCP_SERVICE} && "
        f"grep -Fqx {shlex.quote('Environment=SANDBOX_REMOTE_MCP_MARKER=' + marker)} "
        f"$HOME/.config/systemd/user/{REMOTE_MCP_SERVICE} && "
        f"grep -Fqx {shlex.quote('Environment=SANDBOX_REMOTE_MCP_RUNTIME_REVISION=' + revision)} "
        f"$HOME/.config/systemd/user/{REMOTE_MCP_SERVICE} && "
        f"grep -Fq -- {shlex.quote('--bind ' + bind + ' --port ' + str(port))} "
        f"$HOME/.config/systemd/user/{REMOTE_MCP_SERVICE}; then echo ownership=proven; else echo ownership=ambiguous; fi; "
        if marker else "echo marker=0; "
    )
    # Read only the selected unit's declared runtime revision. The value is
    # validated in the remote probe before it is printed, so malformed or
    # unexpectedly duplicated declarations can never flow into the status
    # envelope (or expose arbitrary unit contents).
    unit_path = f"$HOME/.config/systemd/user/{REMOTE_MCP_SERVICE}"
    revision_program = (
        "import re,sys\n"
        "from pathlib import Path\n"
        "try:\n"
        " lines=Path(sys.argv[1]).read_text().splitlines()\n"
        "except (OSError,UnicodeError):\n"
        " print('remote_revision=unavailable')\n"
        " raise SystemExit\n"
        "prefix='Environment=SANDBOX_REMOTE_MCP_RUNTIME_REVISION='\n"
        "matches=[line[len(prefix):] for line in lines if line.startswith(prefix)]\n"
        "if len(matches)!=1:\n"
        " print('remote_revision=' + ('unavailable' if not matches else 'unknown'))\n"
        " raise SystemExit\n"
        "value=matches[0]\n"
        "print('remote_revision=' + value if re.fullmatch(r'[0-9a-f]{24}', value) else 'remote_revision=unknown')\n"
        "pprefix='Environment=SANDBOX_REMOTE_MCP_CONTROL_PROTOCOL='\n"
        "declared=[line[len(pprefix):] for line in lines if line.startswith(pprefix)]\n"
        "value=declared[0] if len(declared)==1 else ''\n"
        "print('remote_protocol=' + (value if re.fullmatch(r'[1-9][0-9]{0,5}:[1-9][0-9]{0,5}', value) else ('none' if not declared else 'invalid')))"
    )
    revision_probe = (
        f"if test -r \"{unit_path}\" && command -v python3 >/dev/null 2>&1; then "
        f"python3 -c {shlex.quote(revision_program)} \"{unit_path}\"; "
        "else echo remote_revision=unavailable; fi; "
    )
    # Spec 072: the git source revision the last install left behind. Read in
    # this same ssh call, validated remotely before it is printed.
    source_program = (
        "import json,re,sys\n"
        "try:\n"
        " raw=json.loads(open(sys.argv[1],encoding='utf-8').read(4096))\n"
        "except (OSError,ValueError,UnicodeError):\n"
        " print('remote_source=unknown')\n"
        " raise SystemExit\n"
        "value=raw.get('source_revision') if isinstance(raw,dict) and raw.get('schema_version')==1 else None\n"
        "print('remote_source=' + (value if isinstance(value,str) and re.fullmatch(r'[0-9a-f]{40}', value) else 'unknown'))"
    )
    source_probe = (
        f"if test -f \"{_REMOTE_SOURCE_RECEIPT}\" && command -v python3 >/dev/null 2>&1; then "
        f"python3 -c {shlex.quote(source_program)} \"{_REMOTE_SOURCE_RECEIPT}\"; "
        "else echo remote_source=unavailable; fi; "
    )
    listener_probe = (
        f"if command -v ss >/dev/null 2>&1; then listeners=$(ss -H -ltn 'sport = :{port}' 2>/dev/null | awk '{{print $4}}'); "
        f"if printf '%s\\n' \"$listeners\" | grep -Fqx -- {shlex.quote(bind + ':' + str(port))} || printf '%s\\n' \"$listeners\" | grep -Fqx -- {shlex.quote('[' + bind + ']:' + str(port))}; then echo listener=expected; "
        "elif test -z \"$listeners\"; then echo listener=missing; else echo listener=unexpected; fi; "
        "else echo listener=unknown; fi; "
        if bind and port else "echo listener=unknown; "
    )
    auth_program = (
        "import sys, urllib.error, urllib.request; from pathlib import Path; "
        "lines=Path(sys.argv[3]).read_text().splitlines(); "
        "matches=[line.split('=',1)[1] for line in lines if line.startswith('SANDBOX_REMOTE_MCP_TOKEN=')]; "
        "token=matches[0] if len(matches)==1 else ''; "
        "url='http://%s:%s/mcp' % (sys.argv[1], sys.argv[2]); "
        "request=urllib.request.Request(url, headers={'Authorization':'Bearer '+token}); "
        "\ntry:\n response=urllib.request.urlopen(request, timeout=5); print('auth=ok' if response.status in (200,204,400,405,406) else 'auth=failed')\n"
        "except urllib.error.HTTPError as exc:\n print('auth=ok' if exc.code in (200,204,400,405,406) else 'auth=failed')\n"
        "except Exception:\n print('auth=unknown')"
    )
    auth_probe = (
        f"if test -r {_REMOTE_MCP_ENV}; then python3 -c {shlex.quote(auth_program)} "
        f"{shlex.quote(bind)} {port} {_REMOTE_MCP_ENV}; else echo auth=unknown; fi; "
        if bind and port else "echo auth=unknown; "
    )
    if metadata_only or (remote.get('joined') is True
            and remote.get('control_access') == 'tailnet'
            and remote.get('control_transport') == 'tailscale'):
        auth_probe = "echo auth=not_probed; "
    legacy_probe = (
        f"if test -r {_MCP_PIDFILE}; then legacy_pid=$(cat {_MCP_PIDFILE} 2>/dev/null || true); "
        "case \"$legacy_pid\" in ''|*[!0-9]*) echo legacy_pidfile=invalid;; "
        "*) if kill -0 \"$legacy_pid\" 2>/dev/null; then echo legacy_pidfile=present; else echo legacy_pidfile=stale; fi;; esac; "
        "else echo legacy_pidfile=absent; fi"
    )
    pid_probe = (
        "if test -n \"$pid\" && test \"$pid\" != 0 && test -n \"$cgroup\" && "
        "test -r \"/proc/$pid/cgroup\" && grep -Fq \"$cgroup\" \"/proc/$pid/cgroup\"; "
        "then echo pid_ownership=proven; "
        "elif test -n \"$pid\" && test \"$pid\" != 0; then echo pid_ownership=ambiguous; "
        "else echo pid_ownership=not_running; fi; "
    )
    systemd_probe = (
        "if ! command -v systemctl >/dev/null 2>&1; then "
        "echo probe_state=unavailable; echo probe_error=systemd_unavailable; exit 0; fi; "
        "if ! command -v timeout >/dev/null 2>&1; then "
        "echo probe_state=unavailable; echo probe_error=timeout_command_unavailable; exit 0; fi; "
        "probe_state=complete; probe_error=none; "
        f"enabled=$(timeout --signal=TERM --kill-after=1s 2s systemctl --user is-enabled {REMOTE_MCP_SERVICE} 2>/dev/null); "
        "enabled_status=$?; "
        "if test \"$enabled_status\" -eq 124 || test \"$enabled_status\" -eq 137; then "
        "enabled=unknown; probe_state=partial; probe_error=systemctl_probe_timeout; "
        "elif test -z \"$enabled\"; then "
        "enabled=unknown; probe_state=partial; probe_error=systemctl_probe_unavailable; fi; "
        "if test \"$enabled\" = not-found || test \"$enabled\" = unknown; then "
        "active=unknown; pid=unknown; cgroup=; "
        "else "
        f"properties=$(timeout --signal=TERM --kill-after=1s 3s systemctl --user show {REMOTE_MCP_SERVICE} "
        "-p ActiveState -p MainPID -p ControlGroup 2>/dev/null); properties_status=$?; "
        "if test \"$properties_status\" -eq 124 || test \"$properties_status\" -eq 137; then "
        "active=unknown; pid=unknown; cgroup=; probe_state=partial; "
        "if test \"$probe_error\" = none; then probe_error=systemctl_probe_timeout; fi; "
        "elif test \"$properties_status\" -ne 0; then "
        "active=unknown; pid=unknown; cgroup=; probe_state=partial; "
        "if test \"$probe_error\" = none; then probe_error=systemctl_probe_unavailable; fi; "
        "else "
        "active=$(printf '%s\\n' \"$properties\" | sed -n 's/^ActiveState=//p' | head -n 1); "
        "pid=$(printf '%s\\n' \"$properties\" | sed -n 's/^MainPID=//p' | head -n 1); "
        "cgroup=$(printf '%s\\n' \"$properties\" | sed -n 's/^ControlGroup=//p' | head -n 1); "
        "test -n \"$active\" || { active=unknown; probe_state=partial; probe_error=systemctl_probe_incomplete; }; "
        "test -n \"$pid\" || { pid=unknown; probe_state=partial; probe_error=systemctl_probe_incomplete; }; "
        "fi; fi; "
        "printf 'enabled=%s\\nactive=%s\\npid=%s\\nlinger=' \"$enabled\" \"$active\" \"$pid\"; "
        "linger=$(timeout --signal=TERM --kill-after=1s 2s loginctl show-user \"$USER\" -p Linger --value 2>/dev/null); "
        "linger_status=$?; "
        "if test \"$linger_status\" -eq 124 || test \"$linger_status\" -eq 137; then "
        "linger=unknown; probe_state=partial; if test \"$probe_error\" = none; then probe_error=loginctl_probe_timeout; fi; "
        "elif test \"$linger_status\" -ne 0 || test -z \"$linger\"; then "
        "linger=unknown; probe_state=partial; if test \"$probe_error\" = none; then probe_error=loginctl_probe_unavailable; fi; fi; "
        "printf '%s\\nprobe_state=%s\\nprobe_error=%s\\n' \"$linger\" \"$probe_state\" \"$probe_error\"; "
    )
    command = (
        systemd_probe + marker_probe + revision_probe + source_probe + pid_probe
        + listener_probe + auth_probe + legacy_probe
    )
    try:
        if timeout_seconds <= 0:
            return unavailable('remote_service_probe_timeout')
        res = ssh_run(remote, command, timeout=timeout_seconds)
    except subprocess.TimeoutExpired as exc:
        if remote.get('control_transport') == 'tailscale' and tailnet_ssh.symptom(exc) == tailnet_ssh.CHECK_REQUIRED:
            ssh_admission = 'check_required'
        return unavailable("remote_service_probe_timeout")
    except (OSError, subprocess.SubprocessError):
        return unavailable("remote_service_probe_transport_failed")
    if getattr(res, "returncode", 1) != 0:
        if remote.get('control_transport') == 'tailscale':
            # A read, so the symptom is enough here; no acceptance follows from it.
            ssh_admission = {tailnet_ssh.DENIED: 'denied', tailnet_ssh.CHECK_REQUIRED: 'check_required'}.get(
                tailnet_ssh.symptom(res), ssh_admission)
        return unavailable("remote_service_probe_transport_failed")
    ssh_admission = 'admitted'
    if not (getattr(res, "stdout", "") or "").strip():
        return unavailable("remote_service_probe_output_missing")
    values: dict[str, str] = {}
    for line in (res.stdout or "").splitlines():
        key, separator, value = line.partition("=")
        if separator and key in {"enabled", "active", "pid", "linger", "ownership", "remote_revision", "remote_source", "remote_protocol", "pid_ownership", "listener", "auth", "legacy_pidfile", "probe_state", "probe_error"}:
            normalized = value.strip()
            values[key] = normalized if key in {"remote_revision", "remote_source"} else normalized.lower()
    probe_state = values.get("probe_state")
    probe_error = values.get("probe_error")
    if probe_state not in _REMOTE_SERVICE_PROBE_STATES or probe_error is None:
        return unavailable("remote_service_probe_output_invalid")
    if probe_state == "complete":
        if probe_error != "none":
            return unavailable("remote_service_probe_output_invalid")
        probe_error = None
    elif probe_error not in _REMOTE_SERVICE_PROBE_ERRORS:
        probe_error = "remote_service_probe_unavailable"
    installed = values.get("enabled") not in {"", "not-found", "unknown"}
    active = values.get("active") == "active"
    enabled = values.get("enabled") == "enabled"
    linger = values.get("linger") == "yes"
    unit_owned = expected and installed and values.get("ownership") == "proven"
    pid_owned = values.get("pid_ownership", "unknown")
    ownership = (
        "unknown" if probe_state != "complete" else
        "proven" if unit_owned and (not active or pid_owned == "proven") else
        "missing" if not installed else "ambiguous"
    )
    observed_revision = values.get("remote_revision")
    observed_revision_valid = (
        isinstance(observed_revision, str)
        and _REMOTE_MCP_REVISION_RE.fullmatch(observed_revision) is not None
    )
    installed_revision = observed_revision if observed_revision_valid else None
    observed_source = values.get("remote_source")
    installed_source = (
        observed_source if isinstance(observed_source, str)
        and _REMOTE_SOURCE_REVISION_RE.fullmatch(observed_source) else None
    )
    if installed_source is not None:
        _record_controller_hint(remote, installed_source, "probe")
    if observed_revision_valid and local_revision_valid:
        revision_state = "match" if observed_revision == local_revision else "mismatch"
    elif (observed_revision is not None and observed_revision != "unavailable") or not local_revision_valid:
        revision_state = "unknown"
    else:
        revision_state = "unavailable"
    return {
        **({'ssh_access': {'state': ssh_admission, 'transport': 'tailscale'}}
           if remote.get('control_transport') == 'tailscale' else {}),
        "installed": installed, "enabled": enabled, "active": active,
        "linger": linger, "ownership": ownership,
        "service_name": REMOTE_MCP_SERVICE if expected else None,
        "pid_present": values.get("pid", "0") not in {"", "0"},
        "pid_ownership": pid_owned,
        "listener_expected": values.get("listener") == "expected",
        "authenticated": values.get("auth") == "ok",
        "listener_state": values.get("listener", "unknown"),
        "auth_state": values.get("auth", "unknown"),
        "legacy_pidfile": values.get("legacy_pidfile", "unknown"),
        "local_runtime_revision": local_revision if local_revision_valid else None,
        "installed_runtime_revision": installed_revision,
        "installed_source_revision": installed_source,
        "runtime_revision_state": revision_state,
        **_runtime_compatibility_fields(
            local_revision if local_revision_valid else None, installed_revision,
            values.get("remote_protocol"),
            determinate=revision_state in {"match", "mismatch"}),
        "bind": record.get("bind"), "port": record.get("port"),
        "probe_state": probe_state,
        "probe_error": probe_error,
    }


def remote_mcp_service_plan(remote: dict, bind: str, port: int,
                            public_url: str | None = None, *, observed: dict | None = None,
                            preserve_credentials: bool = False) -> dict:
    """Build a no-write migration plan with no secret-bearing fields."""
    public_url = _validate_remote_mcp_public_url(public_url)
    record = remote_mcp_service_record(bind, port, public_url)
    return {
        "status": "planned", "requires_confirm": True,
        "service": record,
        "steps": [
            "prepare the staged Sandbox CLI and MCP virtual environments",
            "refresh and verify the owner-scoped measured image staging helper",
            ("preserve existing owner-only remote credential file" if preserve_credentials else
             "write owner-only remote credential file"), "install Sandbox-owned user unit",
            "reload user manager and enable linger", "enable and verify selected unit",
        ],
        "legacy_pidfile_detected": bool((observed or {}).get("legacy_pidfile") == "present"),
    }


def migrate_remote_mcp_service(remote: dict, bind: str, port: int, token: str | None,
                               public_url: str | None = None, *, confirm: bool = False,
                               legacy_pidfile: bool = False,
                               source_revision: str | None = None,
                               staged_source: dict | None = None,
                               acknowledged_pins=(), preserve_credentials: bool = False,
                               ignored_jobs=()) -> dict:
    """Install the scoped remote service only after explicit confirmation.

    The token is passed through SSH stdin, never embedded in the unit or command.
    A confirmed install runs under the remote pin lock (spec 061 FR-015,
    ``pins.INSTALL_GATE``): it refuses over any binding pin not named in
    ``acknowledged_pins`` and over another running install, and the lock is
    held by the remote install process itself until it exits. Every installer
    path (migrate, ``remote up``, provision) comes through here.

    The runtime is installed side by side (``sandbox.remote_runtime.releases``):
    the gate first builds ``releases/<runtime-rev>`` with no lock held, then,
    under the locks, only flips ``current`` and restarts the service. Jobs run
    in their own systemd scopes from their own release directory, so they
    survive the restart. The gate refuses (``remote_jobs_active``, a PinError
    carrying ``jobs``) only over jobs a restart would still kill: every
    unfinished job on a host still in the old layout (its one-time
    conversion), else only a supervisor left in the service's cgroup.
    """
    if remote.get('joined') is True:
        if (remote.get('control_transport') != 'tailscale' or remote.get('control_access') != 'tailnet'
                or bind != remote.get('tailscale_host') or public_url is not None):
            raise ValueError('joined service lifecycle cannot replace the selected Tailnet transport')
        preserve_credentials, token = True, None
    if preserve_credentials and not (remote.get('joined') is True
            and remote.get('control_transport') == 'tailscale' and remote.get('control_access') == 'tailnet'):
        raise ValueError('preserving credentials requires the joined Tailnet owner path')
    if preserve_credentials and legacy_pidfile:
        raise RuntimeError('owner_service_credential_preservation_unavailable: legacy process requires a separate lifecycle repair')
    from sandbox.remote_runtime.pins import RELEASE_JOBS_GATE_SH
    if not confirm:
        return remote_mcp_service_plan(
            remote, bind, port, public_url,
            observed={"legacy_pidfile": "present"} if legacy_pidfile else None,
            preserve_credentials=preserve_credentials)
    if not preserve_credentials and (not isinstance(token, str) or not token):
        raise ValueError("remote MCP token is required")
    if not preserve_credentials and not re.fullmatch(r"[A-Za-z0-9_-]{32,256}", token):
        raise ValueError("remote MCP token has unsafe characters")
    if not isinstance(source_revision, str) \
            or _REMOTE_SOURCE_REVISION_RE.fullmatch(source_revision) is None:
        raise ValueError("staged Sandbox source revision is unavailable or invalid")
    expected_receipt = json.dumps({"schema_version": 1, "source_revision": source_revision,
        "runtime_revision": staged_source.get("runtime_revision") if isinstance(staged_source, dict)
        else None,
        "archive_digest": staged_source.get("archive_digest") if isinstance(staged_source, dict)
        else None}, sort_keys=True, separators=(",", ":"))
    if (not isinstance(staged_source, dict)
            or set(staged_source) != {"stage_name", "source_revision", "runtime_revision",
                                      "archive_digest", "receipt"}
            or staged_source.get("source_revision") != source_revision
            or re.fullmatch(r"sha256:[0-9a-f]{64}", str(staged_source.get("archive_digest"))) is None
            or re.fullmatch(r"\.sb-src-stage-[0-9a-f]{12}-[0-9a-f]{32}",
                            str(staged_source.get("stage_name"))) is None
            or not str(staged_source.get("stage_name")).startswith(
                ".sb-src-stage-" + source_revision[:12] + "-")
            or staged_source.get("receipt") != expected_receipt):
        raise ValueError("staged Sandbox source authority is unavailable or invalid")
    record = remote_mcp_service_record(bind, port, public_url)
    if preserve_credentials and (remote.get('mcp_service') or {}).get('ownership_marker') != record['ownership_marker']:
        raise RuntimeError('remote_service_ownership_unknown: existing service marker cannot be replaced')
    observed_revision = (remote.get('mcp_service') or {}).get('runtime_revision')
    if preserve_credentials and (not isinstance(observed_revision, str)
                                or _REMOTE_MCP_REVISION_RE.fullmatch(observed_revision) is None):
        raise RuntimeError('owner_service_identity_unavailable: existing unit revision is unavailable')
    if record["runtime_revision"] != staged_source["runtime_revision"]:
        raise ValueError("staged Sandbox runtime record revision does not match exact source")
    plan = {
        "status": "planned", "requires_confirm": True, "service": record,
        "steps": [
            "prepare the staged Sandbox CLI and MCP virtual environments",
            "refresh and verify the owner-scoped measured image staging helper",
            ("preserve existing owner-only remote credential file" if preserve_credentials else
             "write owner-only remote credential file"), "install Sandbox-owned user unit",
            "reload user manager and enable linger", "enable and verify selected unit",
            "restart an active sandbox-web.service onto the new release (skipped when inactive)",
        ],
        "legacy_pidfile_detected": legacy_pidfile,
    }
    unit = render_remote_mcp_unit(
        record["bind"], record["port"], public_url, bound_record=record)
    legacy_child = (
        f"echo $$ > {_MCP_PIDFILE}; exec ./sb mcp --transport streamable-http "
        f"--bind {shlex.quote(bind)} --port {port}"
        + (f" --public-url {shlex.quote(public_url)}" if public_url else "")
        + " </dev/null > /tmp/sandbox-mcp-remote.log 2>&1"
    )
    legacy_restart = (
        "( cd \"$HOME/sandbox/sb-src\"; "
        "SANDBOX_REMOTE_MCP_TOKEN=\"$sandbox_remote_mcp_token\" "
        f"setsid -f sh -c {shlex.quote(legacy_child)} )"
    )
    legacy_preflight = (
        f"legacy_pid=''; if test {1 if legacy_pidfile else 0} = 1; then "
        f"test -r {_MCP_PIDFILE}; legacy_pid=$(cat {_MCP_PIDFILE}); "
        "case \"$legacy_pid\" in ''|*[!0-9]*) exit 42;; esac; "
        "test -r \"/proc/$legacy_pid/cmdline\"; legacy_cwd=$(readlink \"/proc/$legacy_pid/cwd\"); "
        "legacy_cmd=$(tr '\\0' ' ' < \"/proc/$legacy_pid/cmdline\"); "
        "case \"$legacy_cwd\" in \"$HOME/sandbox/sb-src\"|\"$HOME/sandbox/sb-src (deleted)\") ;; *) exit 42;; esac; "
        "case \"$legacy_cmd\" in *'--transport streamable-http'*'--bind " + bind + "'*'--port " + str(port) + "'*) ;; *) exit 42;; esac; fi; "
    )
    unit_ownership_preflight = (
        "if test -f \"$unit_path\"; then "
        f"grep -Fqx {shlex.quote('Environment=SANDBOX_REMOTE_MCP_MARKER=' + record['ownership_marker'])} \"$unit_path\" && "
        f"grep -Fq -- {shlex.quote('--bind ' + bind + ' --port ' + str(port))} \"$unit_path\" && "
        "grep -Fqx 'WorkingDirectory=%h/sandbox/sb-src' \"$unit_path\" || exit 43; fi; "
    )
    normalize_program = _REMOTE_HOME_NORMALIZE_PROGRAM
    from sandbox.remote_runtime import releases
    stage_root = "$HOME/sandbox/" + staged_source["stage_name"]
    origin_path = "$HOME/sandbox/runtime/owner-origin.json"
    # Built and verified with no lock held, while the old service serves
    # (pins.INSTALL_GATE runs it before taking the pin lock).
    prepare = (
        "set -eu; umask 077; "
        "python3 -c " + shlex.quote(normalize_program) + " \"$HOME/sandbox\" </dev/null; "
        + releases.shell("prepare", staged_source["stage_name"], expected_receipt,
                         record["runtime_revision"], source_revision) + " </dev/null"
    )
    credential_preflight = (
        'grep -Fqx ' + shlex.quote('Environment=SANDBOX_REMOTE_MCP_RUNTIME_REVISION=' + observed_revision)
        + ' "$unit_path"; '
        'test -f "$env_path" && test ! -L "$env_path" && '
        'test "$(stat -c \'%u:%a\' "$env_path")" = "$(id -u):600" || exit 43; '
    ) if preserve_credentials else ''
    credential_write = '' if preserve_credentials else (
        "env_tmp=$(mktemp \"$env_path.XXXXXX\"); "
        "printf '%s\\n' \"SANDBOX_REMOTE_MCP_TOKEN=$sandbox_remote_mcp_token\" > \"$env_tmp\"; "
        "chmod 600 \"$env_tmp\"; mv \"$env_tmp\" \"$env_path\"; env_tmp=''; "
    )
    command = (
        "set -eu; umask 077; "
        + ('' if preserve_credentials else 'IFS= read -r sandbox_remote_mcp_token; ') +
        "mkdir -p $HOME/.sandbox $HOME/.config/systemd/user; chmod 700 $HOME/.sandbox; "
        "python3 -c " + shlex.quote(normalize_program) + " \"$HOME/sandbox\" </dev/null; "
        f"unit_path=$HOME/.config/systemd/user/{REMOTE_MCP_SERVICE}; env_path={_REMOTE_MCP_ENV}; "
        + unit_ownership_preflight +
        credential_preflight +
        "backup=$HOME/.sandbox/mcp-remote-backup-$$; mkdir -p \"$backup\"; "
        "early_cleanup() { rm -rf -- \"$backup\" && test ! -e \"$backup\" || exit 44; }; "
        "trap early_cleanup EXIT; chmod 700 \"$backup\"; "
        "had_unit=0; had_env=0; had_active=0; if test -f \"$unit_path\"; then cp \"$unit_path\" \"$backup/unit\"; had_unit=1; fi; "
        "if test -f \"$env_path\"; then cp \"$env_path\" \"$backup/env\"; had_env=1; fi; "
        f"unit_state=$(systemctl --user show --property=LoadState --property=ActiveState --value {REMOTE_MCP_SERVICE} | tr '\\n' ':') || exit 1; "
        "case \"$unit_state\" in loaded:active:) had_active=1;; "
        "loaded:inactive:|not-found:inactive:) :;; *) exit 1;; esac; "
        + legacy_preflight +
        f"stage_root={stage_root}; runtime=$HOME/sandbox/sb-src; origin_path={origin_path}; "
        + releases.define()
        + releases.call("check", record["runtime_revision"]) + " </dev/null; " +
        "activation=''; activation_attempted=0; legacy_stopped=0; unit_tmp=''; env_tmp=''; "
        "restore_file() { saved=$1; target=$2; tmp=$(mktemp \"$target.rollback.XXXXXX\") || return 1; "
        "cp \"$saved\" \"$tmp\" && chmod 600 \"$tmp\" && mv \"$tmp\" \"$target\" || "
        "{ rm -f -- \"$tmp\"; return 1; }; }; "
        # The install gate holds the job registry's admission lock until this
        # file exists (pins.INSTALL_GATE). Release it only once the old service
        # is stopped and before any service starts: a starting service writes
        # the registry, so it would wait on the lock.
        + RELEASE_JOBS_GATE_SH + SERVICE_STAYS_UP_SH +
        "rollback() { set +e; failed=0; "
        f"systemctl --user stop {REMOTE_MCP_SERVICE}; release_jobs_gate || failed=1; "
        f"if test \"$had_active\" = 0; then systemctl --user stop {REMOTE_MCP_SERVICE}; stop_rc=$?; "
        "if test \"$stop_rc\" != 0 && test \"$stop_rc\" != 5; then failed=1; fi; fi; "
        "if test \"$had_unit\" = 1; then restore_file \"$backup/unit\" \"$unit_path\" || failed=1; else rm -f \"$unit_path\" || failed=1; fi; "
        "if test \"$had_env\" = 1; then restore_file \"$backup/env\" \"$env_path\" || failed=1; else rm -f \"$env_path\" || failed=1; fi; "
        "systemctl --user daemon-reload || failed=1; "
        "if test -n \"$activation\"; then " + releases.call("revert", "$activation")
        + " </dev/null || failed=1; elif test \"$activation_attempted\" = 1; then failed=1; fi; "
        f"if test \"$failed\" = 0 && test \"$had_active\" = 1; then systemctl --user restart {REMOTE_MCP_SERVICE} && systemctl --user is-active --quiet {REMOTE_MCP_SERVICE} || failed=1; fi; "
        "if test \"$failed\" = 0 && test \"$legacy_stopped\" = 1; then " + legacy_restart + " || failed=1; fi; "
        f"if test \"$failed\" != 0; then systemctl --user stop {REMOTE_MCP_SERVICE} || failed=1; fi; "
        # Watched after the stop above: a restored service that dies stays under
        # systemd's own restarts, and the backup is kept (exit 44).
        "if test \"$failed\" = 0 && test \"$had_active\" = 1; then service_stays_up || failed=1; fi; "
        "if test -n \"$unit_tmp\"; then rm -f -- \"$unit_tmp\" || failed=1; fi; "
        "if test -n \"$env_tmp\"; then rm -f -- \"$env_tmp\" || failed=1; fi; "
        "if test \"$failed\" = 0; then rm -rf -- \"$backup\" || failed=1; test ! -e \"$backup\" || failed=1; fi; "
        "test \"$failed\" = 0; }; "
        "on_exit() { status=$?; trap - EXIT; rollback || exit 44; exit \"$status\"; }; "
        "trap on_exit EXIT; activation_attempted=1; "
        "activation=$(" + releases.call("activate", record["runtime_revision"], "$unit_path", "$origin_path")
        + " </dev/null) || { activated_rc=$?; if test \"$activated_rc\" = 3; then activation_attempted=0; fi; exit 1; }; "
        "test -n \"$activation\" || exit 1; "
        "unit_tmp=$(mktemp \"$unit_path.XXXXXX\"); cat > \"$unit_tmp\" <<'UNIT'\n"
        + unit + "UNIT\n"
        "chmod 600 \"$unit_tmp\"; mv \"$unit_tmp\" \"$unit_path\"; unit_tmp=''; "
        + credential_write +
        "if test -n \"$legacy_pid\"; then kill \"$legacy_pid\"; rm -f " + _MCP_PIDFILE + "; legacy_stopped=1; fi; "
        "if ! systemctl --user daemon-reload || ! loginctl enable-linger \"$USER\"; then "
        "exit 1; fi; "
        # A first install has no loaded unit to reset.  Keep reset narrowly
        # scoped, but do not let that benign condition bypass the required
        # enablement and active-state checks below.
        f"systemctl --user reset-failed {REMOTE_MCP_SERVICE} || true; "
        # `enable --now` does not restart an already-active unit.  The
        # credential EnvironmentFile was replaced above, so explicitly stop and
        # start the Sandbox-owned unit to ensure its bearer middleware receives
        # the newly minted token rather than retaining an old process
        # environment. The job admission lock is released between the two.
        f"if ! systemctl --user enable {REMOTE_MCP_SERVICE} || ! systemctl --user stop {REMOTE_MCP_SERVICE} "
        "|| ! release_jobs_gate; then exit 1; fi; "
        f"if ! systemctl --user start {REMOTE_MCP_SERVICE} || ! service_stays_up; then "
        "exit 1; fi; trap - EXIT; activation=''; "
        # Spec 072: leave the installed git source revision where the status
        # probe can read it. A reused release names the source it was built
        # from, not this one. The service is already live, so this is best
        # effort and can never fail the install.
        + "mkdir -p \"$HOME/sandbox/runtime\" || true; "
        + releases.call("source", record["runtime_revision"], _REMOTE_SOURCE_RECEIPT)
        + f" </dev/null || rm -f -- \"{_REMOTE_SOURCE_RECEIPT}\" || true; "
        + _owner_origin_command(remote, record) +
        # Best effort: the service is live. Keep what this release ran with
        # for a later rollback, move an active panel unit (sandbox-web)
        # onto the new release, then drop old releases nothing references.
        "{ " + releases.call("record", record["runtime_revision"], "$unit_path",
                             "$HOME/sandbox/runtime/source-revision.json", "$origin_path")
        + " </dev/null; " + releases.call("panels") + " </dev/null || true; "
        + releases.call("gc") + " </dev/null >/dev/null; } || true; "
        "rm -rf -- \"$stage_root\" \"$backup\"; "
        "test ! -e \"$backup\""
    )
    from sandbox.remote_runtime.pins import (
        JOBS_ACTIVE, JOBS_GATE_UNAVAILABLE, PinError, install_gate_command, install_gate_refusal,
    )
    try:
        gated = install_gate_command(record["runtime_revision"], acknowledged_pins, command,
                                     ignored_jobs=ignored_jobs, prepare=prepare)
    except PinError as exc:
        raise RuntimeError(f"{exc.code}: {exc}") from None
    try:
        res = ssh_run(remote, gated, timeout=1200,
                      input_data=None if preserve_credentials else token + "\n")
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("timed out installing the remote MCP service") from exc
    if res.returncode != 0:
        refusal = install_gate_refusal(res.returncode, res.stdout)
        if refusal is not None and refusal.code in {JOBS_ACTIVE, JOBS_GATE_UNAVAILABLE}:
            raise refusal  # carries .code and, for active jobs, .jobs
        if refusal is not None:
            raise RuntimeError(f"{refusal.code}: {refusal}")
        if res.returncode in {42, 43}:
            raise RuntimeError("remote_service_ownership_unknown")
        if res.returncode == 44:
            raise RuntimeError("remote_service_rollback_indeterminate")
        detail = _safe_remote_diagnostic(res, remote, limit=500)
        if detail:
            raise RuntimeError(f"could not install the remote MCP service: {detail}")
        raise RuntimeError("could not install the remote MCP service")
    _record_controller_hint(remote, source_revision, "install")
    return _with_panels({**plan, "status": "applied", "service": record}, res.stdout)


def _with_panels(result: dict, stdout) -> dict:
    """Add the panel unit restart report (releases ``panels``) to a result."""
    from sandbox.remote_runtime import releases
    report = releases.parse_panels(stdout)
    result["panels"] = report
    warnings = releases.panel_warnings(report)
    if warnings:
        result["warnings"] = [*(result.get("warnings") or ()), *warnings]
    return result


def remote_runtime_releases(remote: dict) -> dict:
    """Read-only side-by-side release listing (sandbox.remote_runtime.releases)."""
    from sandbox.remote_runtime import releases
    try:
        res = ssh_run(remote, releases.shell("list"), timeout=30)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("timed out listing remote runtime releases") from exc
    try:
        listing = json.loads((res.stdout or "").strip().splitlines()[-1]) if res.returncode == 0 else None
    except (ValueError, IndexError):
        listing = None
    if not isinstance(listing, dict) or listing.get("layout") not in {"releases", "legacy", "absent"}:
        raise RuntimeError("remote runtime releases could not be listed")
    return listing


def rollback_remote_mcp_service(remote: dict, *, confirm: bool = False,
                                acknowledged_pins=(), ignored_jobs=()) -> dict:
    """Flip ``current`` back to ``previous`` and restart onto it.

    The release's own recorded unit, source receipt and owner origin record go
    back with it, so the service runs exactly what that release ran with.
    Runs under the same install gate as a migrate (pins, job admission), for
    seconds: nothing is built.
    """
    from sandbox.remote_runtime import releases
    from sandbox.remote_runtime.pins import (
        JOBS_ACTIVE, JOBS_GATE_UNAVAILABLE, PinError, RELEASE_JOBS_GATE_SH,
        install_gate_command, install_gate_refusal,
    )
    listing = remote_runtime_releases(remote)
    previous = listing.get("previous")
    by_name = {item.get("name"): item for item in listing.get("releases") or ()}
    target = (by_name.get(previous) or {}).get("runtime_revision")
    plan = {"status": "planned", "requires_confirm": True, "layout": listing["layout"],
            "current": listing.get("current"), "previous": previous,
            "target_runtime_revision": target, "releases": listing.get("releases")}
    usable = (listing["layout"] == "releases" and previous and previous != listing.get("current")
              and (by_name.get(previous) or {}).get("complete") is True
              and isinstance(target, str) and _REMOTE_MCP_REVISION_RE.fullmatch(target))
    if not usable:
        plan["blockers"] = [{"code": "remote_runtime_rollback_unavailable"}]
    if not confirm:
        return plan
    if not usable:
        raise RuntimeError("remote_runtime_rollback_unavailable: no complete previous release")
    unit_path = f"$HOME/.config/systemd/user/{REMOTE_MCP_SERVICE}"
    receipt, origin = "$HOME/sandbox/runtime/source-revision.json", "$HOME/sandbox/runtime/owner-origin.json"
    service = REMOTE_MCP_SERVICE
    command = (
        "set -eu; umask 077; " + releases.define() +
        f"unit_path={unit_path}; receipt={receipt}; origin_path={origin}; "
        "name=$(" + releases.call("rollback-target") + " </dev/null); "
        f"test \"$name\" = {shlex.quote(previous)}; "
        "mkdir -p \"$HOME/.sandbox\"; backup=$(mktemp -d \"$HOME/.sandbox/mcp-rollback-XXXXXX\"); "
        "for f in unit_path receipt origin_path; do eval p=\\$$f; "
        "if test -f \"$p\"; then cp -p \"$p\" \"$backup/$f\"; fi; done; "
        + RELEASE_JOBS_GATE_SH + SERVICE_STAYS_UP_SH +
        "activation=''; activation_attempted=0; "
        "undo() { set +e; failed=0; systemctl --user stop " + service + "; release_jobs_gate || failed=1; "
        "for f in unit_path receipt origin_path; do eval p=\\$$f; "
        "if test -f \"$backup/$f\"; then cp -p \"$backup/$f\" \"$p\" || failed=1; else rm -f -- \"$p\"; fi; done; "
        "systemctl --user daemon-reload || failed=1; "
        "if test -n \"$activation\"; then " + releases.call("revert", "$activation") + " </dev/null || failed=1; "
        "elif test \"$activation_attempted\" = 1; then failed=1; fi; "
        "if test \"$failed\" = 0; then systemctl --user start " + service + " && service_stays_up || failed=1; fi; "
        "test \"$failed\" = 0; }; "
        # The backup is the only recovery copy: keep it when undo failed.
        "on_exit() { rc=$?; trap - EXIT; if test \"$rc\" != 0; then undo || rc=44; fi; "
        "if test \"$rc\" != 44; then rm -rf -- \"$backup\"; fi; exit \"$rc\"; }; trap on_exit EXIT; "
        + releases.call("restore", "$name", "$unit_path", "$receipt", "$origin_path") + " </dev/null; "
        "activation_attempted=1; "
        "activation=$(" + releases.call("activate", "$name", "$unit_path", "$origin_path") + " </dev/null) "
        "|| { activated_rc=$?; if test \"$activated_rc\" = 3; then activation_attempted=0; fi; exit 1; }; "
        "test -n \"$activation\"; systemctl --user daemon-reload; "
        f"systemctl --user stop {service}; release_jobs_gate; "
        f"systemctl --user start {service}; service_stays_up; "
        # Best effort, after the service is live: move an active panel unit
        # (sandbox-web) onto the restored release.
        + releases.call("panels") + " </dev/null || true"
    )
    try:
        gated = install_gate_command(target, acknowledged_pins, command, ignored_jobs=ignored_jobs)
    except PinError as exc:
        raise RuntimeError(f"{exc.code}: {exc}") from None
    try:
        res = ssh_run(remote, gated, timeout=180)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("timed out rolling back the remote runtime") from exc
    if res.returncode != 0:
        refusal = install_gate_refusal(res.returncode, res.stdout)
        if refusal is not None and refusal.code in {JOBS_ACTIVE, JOBS_GATE_UNAVAILABLE}:
            raise refusal
        if refusal is not None:
            raise RuntimeError(f"{refusal.code}: {refusal}")
        if res.returncode == 44:
            raise RuntimeError("remote_service_rollback_indeterminate")
        detail = _safe_remote_diagnostic(res, remote, limit=500)
        raise RuntimeError("could not roll back the remote runtime" + (f": {detail}" if detail else ""))
    # The restored unit carries this release's revision. Bind, port and
    # marker are this remote's registration, which a rollback never changes.
    service_record = {**(remote.get("mcp_service") or {}), "runtime_revision": target}
    return _with_panels({**plan, "status": "rolled_back", "service": service_record}, res.stdout)


def resolve_tailscale_ip(remote: dict) -> str:
    """The remote's own Tailscale IPv4 address -- the ONLY address the remote
    MCP server may bind to (spec FR-014, never 0.0.0.0)."""
    res = ssh_run(remote, "tailscale ip -4", timeout=15)
    ip = (res.stdout or "").strip().splitlines()[0] if res.stdout else ""
    if res.returncode != 0 or not ip:
        raise RuntimeError(
            f"could not resolve a Tailscale IP on the remote -- is Tailscale "
            f"installed and joined? {_safe_remote_diagnostic(res, remote, limit=500)}"
        )
    return ip


def configure_https_proxy(remote: dict, public_host: str, port: int) -> None:
    """Install/configure Caddy so the public HTTPS control endpoint routes by
    hostname to the loopback-bound MCP server. This intentionally uses a named
    virtual host rather than raw public ports so the VPS can also host Next.js
    or other apps through their own Caddy site blocks."""
    public_host = _validate_hostname(public_host, "public HTTPS control host")
    if _require_front_door(remote, "control_route") == "nginx":
        from sandbox.hosting.front_door import nginx as nginx_edge
        nginx_edge.configure_control_route(remote, public_host, int(port))
        return
    cmd = _caddy_proxy_command(public_host, port, "sandbox-mcp")
    res = ssh_run(remote, cmd, timeout=180)
    if res.returncode != 0:
        raise RuntimeError(
            f"could not configure HTTPS control proxy: "
            f"{_safe_remote_diagnostic(res, remote, limit=1000)}"
        )


def start_remote_mcp_server(remote: dict, bind: str, port: int, token: str,
                            public_url: str | None = None, *,
                            source_revision: str | None = None,
                            staged_source: dict | None = None) -> dict:
    """Compatibility wrapper for the confirmed, systemd-owned service path."""
    return migrate_remote_mcp_service(
        remote, bind, port, token, public_url, confirm=True,
        source_revision=source_revision, staged_source=staged_source)


def stop_remote_mcp_server(remote: dict) -> None:
    """Stop only the Sandbox-owned unit; legacy PID data is detection-only."""
    status = remote_mcp_service_status(remote)
    if status.get("probe_state", "complete") != "complete":
        raise RuntimeError(status.get("probe_error") or "remote_service_probe_unavailable")
    if status["ownership"] != "proven":
        raise RuntimeError("remote_service_ownership_unknown")
    res = ssh_run(remote, f"systemctl --user stop {REMOTE_MCP_SERVICE}", timeout=20)
    if res.returncode != 0:
        raise RuntimeError("could not stop the selected remote MCP service")


def reject_herd_projects(pconf: dict) -> None:
    """Spec FR-013: a project configured for sandbox's macOS-native,
    Docker-less Herd runtime has no remote equivalent (Herd relies on a host
    Laravel Herd install + host MySQL -- there is no VPS-side analog). Refuse
    cleanly with an actionable message rather than attempting something that
    cannot work remotely. Raises ValueError; callers die() with the message."""
    if (pconf or {}).get("server") == "herd":
        raise ValueError(
            "this project is configured for Herd (\"server\": \"herd\") -- Herd "
            "is a macOS-native, Docker-less runtime with no remote equivalent. "
            "Remote hosting requires the Docker path -- use a different "
            "`server` value (e.g. \"nginx\") for a project you want to deploy "
            "or run remotely."
        )
