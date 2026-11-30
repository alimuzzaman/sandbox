"""Container cessation for WordPress exec jobs (job kind ``wordpress-exec``).

A WordPress exec job runs its argv in one one-off container of the wp
service. The container outlives its docker client, so a job that may have
created one keeps its workspace lease until its one create is accounted for
and Docker shows that container gone. This module is the one place that rule
lives; the supervisor, ``sb job-reconcile`` and the registry's terminal,
release and reaper guards all call it.

Recorded state, checked against Docker, decides; process scans do not:

* Before the child starts, the supervisor records the binding
  (``exec_container_bound``): the engine (a local unix socket as a literal
  ``unix://`` endpoint, the socket's identity, and the ``docker info`` ID),
  a random label nonce and the hash of a one-time launch token. The token
  reaches the child through a pipe only after the child's identity is
  persisted (``exec_launch_authorized``).
* The child records ``exec_create_sent`` before its one create, in a
  transaction that fails once the launch was revoked. The handoff to
  Compose then has two phases, and no Docker call or pipe write ever runs
  inside a transaction: phase 1 records the launch intent
  (``exec_create_spawned``, the Compose launcher's PID and group) in one
  short write transaction and commits; outside any transaction the daemon
  ID is checked; phase 2, under the job's gate lock (``gate_locked``,
  which job-cancel and the fence also commit under), checks cancellation,
  the job's lifecycle and the deadline and either writes "go" to the
  launcher's pipe or records ``exec_gate_closed`` (proof that "go" was
  never written) and writes nothing. The launcher (``exec_gate.py``) makes
  its marker durable after reading "go" and before Compose runs. Docker's
  acknowledged container ID (``exec_container_created``) is recorded before
  the start. The intent, the ID and the start
  (``may_start``) each read the job's lifecycle in their own write
  transaction and refuse once it is not ``running``: ``sb job-cancel``
  commits ``cancelling`` before it signals, so a recorded cancel stops the
  next step even before the signal lands. The lost-supervisor fence checks
  the create in the same kind of transaction, and settlement acts only on
  the create state it planned from.
* A proof (``exec_container_removed``) is recorded only by the supervisor or a
  reconciler. These states never reached Docker and are proven without it,
  so a refusal before launch releases even when the engine is gone (Docker
  is listed once, best effort: a container that carries the label anyway
  holds the job; an engine that does not answer does not):
  - never sent: the launch is now revoked (``exec_launch_revoked``, written
    in the same kind of transaction, so no create can follow);
  - sent with no launch intent, and the child gone (its recorded identity,
    so a reused PID counts as gone): revoked the same way, so "go" can no
    longer be written;
  - intent followed by ``exec_gate_closed``: "go" was never written.
  The rest are checked on the recorded daemon (its ID answering at the
  recorded endpoint, a restarted engine's new socket included):
  - created: the recorded container ID no longer exists and no container
    carries the label;
  - an intent with no gate record (unknown: "go" may have been written):
    the launcher creates a marker file after it reads "go" and before
    Compose runs. With the child, the launcher and its whole process group
    gone and no marker, Compose never ran, and it is proven like the states
    above (``gate_unopened``). Otherwise one labelled container is adopted
    (its ID recorded first) and then removed; an empty listing proves
    nothing (a create can land after it) and holds the fence, for a later
    pass or an operator's plan-bound release (``sb job-reconcile --job-id ID
    --release-unknown-create --reason ...``).
  A proof must name the current binding and the fence generation it was
  planned under.
* These events are written only here; the registry's generic event writer
  refuses them (RESERVED_EVENTS). The child's receipt reports the command
  outcome only.

The workspace lease stays the scheduler's; a separate per-instance lock
(``exec_instance_locks``), taken at admission, keeps two exec jobs from
running in one instance whatever their workspace labels.

Keep this module out of the protocol shape sources: it writes only registry
rows, never controller-to-runtime payloads.
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import secrets
import select
import time
from datetime import datetime, timezone
from pathlib import Path

BOUND_KINDS = frozenset({"wordpress-exec"})
BOUND = "exec_container_bound"
AUTHORIZED = "exec_launch_authorized"
CREATE_SENT = "exec_create_sent"
CREATE_SPAWNED = "exec_create_spawned"
CREATED = "exec_container_created"
REVOKED = "exec_launch_revoked"
GATE_CLOSED = "exec_gate_closed"
REMOVED = "exec_container_removed"
ATTEMPT = "exec_cleanup_attempt"
RESERVED_EVENTS = frozenset({BOUND, AUTHORIZED, CREATE_SENT, CREATE_SPAWNED, CREATED, REVOKED,
                             GATE_CLOSED, REMOVED, ATTEMPT})
FENCE = "supervisor_stop_uncertain"
CLEANUP_REASON = "exec_container_cleanup_unverified"
RECONCILED_REASON = "exec_container_reconciled"
RECEIPT_NAME = "exec-container.json"
OVERRIDE_NAME = "exec-service.json"
GATE_MARKER_NAME = "exec-gate-opened"
GATE_LOCK_NAME = "exec-gate.lock"
GATE_LOCK_SECONDS = 10.0
RECEIPT_MAX_BYTES = 4096
REFUSAL = "owned work cessation is uncertain; retain job authority"
RETRY_SECONDS = 60.0
GATE_SECONDS = 30.0
_ACTIVE = ("running", "cancelling")
_TOKEN_BYTES = 32


def project_name(job_id: str) -> str:
    """The job's own Compose project, apart from the stack's."""
    from .models import validate_job_id
    return "sandbox-exec-" + validate_job_id(job_id)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


# -- receipts (command outcome only) ----------------------------------------

def write_receipt(path, record: dict) -> None:
    """Atomically record the command's outcome for the job's supervisor."""
    if not path:
        return
    target = str(path)
    temporary = f"{target}.{os.getpid()}.tmp"
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w") as handle:
        json.dump({"schema": 1, **record}, handle, sort_keys=True)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, target)


def read_receipt(path) -> dict | None:
    try:
        raw = Path(path).read_bytes()
    except OSError:
        return None
    try:
        record = json.loads(raw) if len(raw) <= RECEIPT_MAX_BYTES else None
    except ValueError:
        record = None
    return record if isinstance(record, dict) and record.get("schema") == 1 else None


# -- events -----------------------------------------------------------------

def _events(connection, job_id: str, kind: str) -> list[tuple[int, dict]]:
    rows = connection.execute(
        "SELECT sequence, payload_json FROM job_events WHERE job_id=? AND kind=? "
        "ORDER BY sequence", (job_id, kind)).fetchall()
    events = []
    for sequence, payload in rows:
        try:
            value = json.loads(payload)
        except (TypeError, ValueError):
            value = {}
        events.append((int(sequence), value if isinstance(value, dict) else {}))
    return events


def _last(connection, job_id: str, kind: str):
    events = _events(connection, job_id, kind)
    return events[-1] if events else None


def _insert_event(connection, job_id: str, kind: str, payload: dict) -> int:
    sequence = int(connection.execute(
        "SELECT COALESCE(MAX(sequence), -1) + 1 FROM job_events WHERE job_id=?",
        (job_id,)).fetchone()[0])
    connection.execute(
        "INSERT INTO job_events(job_id, sequence, kind, occurred_at, payload_json) VALUES(?,?,?,?,?)",
        (job_id, sequence, kind, _now(), json.dumps(payload, sort_keys=True)))
    return sequence


def _binding(connection, job_id: str) -> dict | None:
    bound = _last(connection, job_id, BOUND)
    return bound[1] if bound is not None else None


def binding(repository, job_id: str) -> dict | None:
    with repository.transaction() as connection:
        return _binding(connection, job_id)


def _for_binding(connection, job_id: str, kind: str, current: dict | None) -> list[tuple[int, dict]]:
    if current is None:
        return []
    return [(sequence, payload) for sequence, payload in _events(connection, job_id, kind)
            if payload.get("binding") == current.get("binding")]


def creation(connection, job_id: str, current: dict | None) -> tuple[str, str | None]:
    """The job's one create, with its container ID.

    ``never_sent``; ``unspawned`` (sent, no launch intent: "go" was never
    written); ``gate_closed`` (launch intent, then the child recorded that it
    never wrote "go"); ``unknown`` (launch intent and nothing after it: "go"
    may have been written); ``created``.
    """
    if not _for_binding(connection, job_id, CREATE_SENT, current):
        return "never_sent", None
    created = _for_binding(connection, job_id, CREATED, current)
    if created:
        return "created", created[-1][1].get("container_id")
    if not _for_binding(connection, job_id, CREATE_SPAWNED, current):
        return "unspawned", None
    if _for_binding(connection, job_id, GATE_CLOSED, current):
        return "gate_closed", None
    return "unknown", None


def _valid_proof(connection, job_id: str, payload: dict, current: dict | None) -> bool:
    """A proof counts only for the current binding and the create it accounts for."""
    if current is None or payload.get("binding") != current.get("binding") \
            or payload.get("removed_verified") is not True:
        return False
    state, container_id = creation(connection, job_id, current)
    source = payload.get("source")
    if source == "create_never_sent":
        return state == "never_sent" and bool(_for_binding(connection, job_id, REVOKED, current))
    if source == "create_never_issued":
        return state == "unspawned" and bool(_for_binding(connection, job_id, REVOKED, current))
    if source == "gate_closed":
        return state == "gate_closed"
    if source == "gate_unopened":
        evidence = payload.get("evidence")
        return (state == "unknown" and isinstance(evidence, dict)
                and all(evidence.get(name) is True for name in _LAUNCH_EVIDENCE)
                and evidence.get("gate_opened") is False)
    if source == "operator_release":
        return (state == "unknown" and bool(payload.get("actor"))
                and bool(payload.get("reason")) and isinstance(payload.get("evidence"), dict))
    return source == "docker" and state == "created" and payload.get("container_id") == container_id


def _proofs(connection, job_id: str, current: dict | None) -> list[int]:
    return [sequence for sequence, payload in _events(connection, job_id, REMOVED)
            if _valid_proof(connection, job_id, payload, current)]


def authority_refusal(connection, job_id: str) -> str | None:
    """Why this job may not become terminal or release a lease, or None.

    Runs inside the registry's own transaction. A stop fence holds until a
    newer valid proof; a bound container holds until any valid proof.
    """
    current = _binding(connection, job_id)
    proofs = _proofs(connection, job_id, current)
    fence = _last(connection, job_id, FENCE)
    if fence is not None and not any(sequence > fence[0] for sequence in proofs):
        return REFUSAL
    if current is not None and not proofs:
        return REFUSAL
    return None


def fence_generation(connection, job_id: str) -> int:
    return len(_events(connection, job_id, FENCE))


# -- binding and launch authorization ---------------------------------------

def daemon_identity():
    """The pinned engine (dict), ``None`` when unavailable, or the refusal text (str)."""
    try:
        from sandbox.core import ExecDaemonUnsupported, exec_daemon_identity
    except Exception:  # noqa: BLE001 - no engine means no launch
        return None
    try:
        return exec_daemon_identity()
    except ExecDaemonUnsupported as exc:
        return str(exc)
    except (Exception, SystemExit):  # noqa: BLE001
        return None


def bind(repository, job_id: str, daemon: dict, *, gate_lock=None) -> tuple[dict, str]:
    """Record the binding before the child starts; returns ``(binding, token)``.

    ``gate_lock`` is the job's gate lock file in its private directory: the
    child holds it while it writes "go", job-cancel and the fence while they
    commit (``gate_locked``).
    """
    token = secrets.token_hex(_TOKEN_BYTES // 2)
    value = {"binding": secrets.token_hex(16), "token_sha256": _digest(token),
             **{key: daemon.get(key) for key in (
                 "endpoint", "docker_context", "socket", "socket_id", "daemon_id")},
             **({} if gate_lock is None else {"gate_lock": str(gate_lock)})}
    with repository.transaction(immediate=True) as connection:
        _insert_event(connection, job_id, BOUND, value)
    return value, token


def authorize(repository, job_id: str, value: dict) -> None:
    """Allow the child's launch; call only after its identity is persisted."""
    with repository.transaction(immediate=True) as connection:
        _insert_event(connection, job_id, AUTHORIZED, {"binding": value["binding"]})


@contextlib.contextmanager
def gate_lock(path, *, timeout: float | None = None):
    """Hold the job's gate lock (an exclusive flock); TimeoutError after ``timeout`` seconds.

    The child holds it from its last checks to its "go"; job-cancel and the
    fence hold it while they commit, so a cancel lands either before "go"
    (which it refuses) or after "go" was written. Held for a database read
    and a pipe write at most, never across a Docker call.
    """
    timeout = GATE_LOCK_SECONDS if timeout is None else timeout
    descriptor = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        end = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= end:
                    raise TimeoutError("the job's exec gate lock is held") from None
                time.sleep(0.01)
        yield
    finally:
        os.close(descriptor)


def gate_lock_path(job_id: str, current: dict | None) -> Path | None:
    path = Path(str((current or {}).get("gate_lock") or ""))
    return path if path.name == GATE_LOCK_NAME and path.parent.name == job_id else None


@contextlib.contextmanager
def gate_locked(repository, job_id: str, *, timeout: float | None = None):
    """Hold the job's gate lock when its binding names one; otherwise nothing to hold.

    A job with no binding has no child that can write "go". Read the binding
    before taking the lock and never hold a database transaction while
    waiting for it.
    """
    try:
        path = gate_lock_path(job_id, binding(repository, job_id))
    except Exception:  # noqa: BLE001 - no readable binding: no gate to hold
        path = None
    if path is None or not path.parent.is_dir():
        yield
        return
    with gate_lock(path, timeout=timeout):
        yield


def _authorized(connection, job_id: str, current: dict | None) -> bool:
    return bool(_for_binding(connection, job_id, AUTHORIZED, current))


def read_gate(descriptor, *, timeout: float = GATE_SECONDS) -> str | None:
    """The launch token the supervisor writes to the child's gate pipe, or None."""
    try:
        fd = int(descriptor)
    except (TypeError, ValueError):
        return None
    data = b""
    end = time.monotonic() + timeout
    try:
        while len(data) < _TOKEN_BYTES:
            remaining = end - time.monotonic()
            if remaining <= 0 or not select.select([fd], [], [], remaining)[0]:
                return None
            chunk = os.read(fd, _TOKEN_BYTES - len(data))
            if not chunk:
                return None
            data += chunk
    except OSError:
        return None
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)
    token = data.decode("ascii", "replace")
    return token if len(token) == _TOKEN_BYTES and all(c in "0123456789abcdef" for c in token) else None


def instance_lock_key(project_root: str, label: str | None) -> str:
    """The execution host's lock on one instance: its project root and label."""
    root = os.path.realpath(str(project_root))
    return "wp-exec-" + _digest(f"{root}\0{label or 'default'}")[:24]


def _open(registry_path, *, read_only: bool):
    from .registry import JobRepository
    return JobRepository.open_existing(Path(registry_path), read_only=read_only)


def verify_launch(registry_path, job_id: str, token: str | None, lock_key: str):
    """``(binding, None)`` when this job may launch in this instance, else ``(None, why)``.

    The job must be running, of a bound kind, hold its workspace lease and
    the instance lock, and the token must match its authorized binding.
    """
    if not token:
        return None, "the supervisor did not authorize this launch"
    try:
        repository = _open(registry_path, read_only=True)
    except Exception:  # noqa: BLE001 - an unreadable record authorizes nothing
        return None, "the job record is unavailable"
    try:
        with repository.transaction() as connection:
            row = connection.execute("SELECT kind, lifecycle FROM jobs WHERE job_id=?",
                                     (job_id,)).fetchone()
            current = _binding(connection, job_id)
            lease = connection.execute("SELECT 1 FROM workspace_leases WHERE job_id=? LIMIT 1",
                                       (job_id,)).fetchone()
            lock = _lock_holder(connection, lock_key)
            authorized = _authorized(connection, job_id, current)
    finally:
        repository.close()
    if row is None or row[0] not in BOUND_KINDS or row[1] != "running":
        return None, "the job is not a running WordPress exec job"
    if current is None or current.get("token_sha256") != _digest(token) or not authorized:
        return None, "the launch token does not match the job's binding"
    if lease is None or lock != job_id:
        return None, "the job does not hold this instance's lease and lock"
    return current, None


def begin_create(registry_path, job_id: str, nonce: str, *, override=None) -> bool:
    """Record that the one create is about to be sent; False once the launch is revoked.

    ``override`` is the generated Compose file the create uses; settlement
    deletes it.
    """
    repository = _open(registry_path, read_only=False)
    try:
        with repository.transaction(immediate=True) as connection:
            row = connection.execute("SELECT lifecycle FROM jobs WHERE job_id=?",
                                     (job_id,)).fetchone()
            current = _binding(connection, job_id)
            if (row is None or row[0] != "running" or current is None
                    or current.get("binding") != nonce
                    or _for_binding(connection, job_id, REVOKED, current)
                    or _for_binding(connection, job_id, CREATE_SENT, current)):
                return False
            _insert_event(connection, job_id, CREATE_SENT, {
                "binding": nonce, "override": None if override is None else str(override)})
        return True
    finally:
        repository.close()


def _running(connection, job_id: str) -> bool:
    """The job's durable lifecycle still lets its child go on: running, not cancelling or terminal."""
    row = connection.execute("SELECT lifecycle FROM jobs WHERE job_id=?", (job_id,)).fetchone()
    return row is not None and row[0] == "running"


def lifecycle(registry_path, job_id: str) -> str | None:
    """The job's recorded lifecycle, for the child to say why a step was refused."""
    try:
        repository = _open(registry_path, read_only=True)
    except Exception:  # noqa: BLE001 - unreadable: no answer
        return None
    try:
        with repository.transaction() as connection:
            row = connection.execute("SELECT lifecycle FROM jobs WHERE job_id=?",
                                     (job_id,)).fetchone()
        return None if row is None else row[0]
    finally:
        repository.close()


def create_state(registry_path, job_id: str, nonce: str) -> str | None:
    """The child's own create as recorded for its binding, or None."""
    try:
        repository = _open(registry_path, read_only=True)
    except Exception:  # noqa: BLE001
        return None
    try:
        with repository.transaction() as connection:
            current = _binding(connection, job_id)
            if current is None or current.get("binding") != nonce:
                return None
            return creation(connection, job_id, current)[0]
    finally:
        repository.close()


def record_spawned(registry_path, job_id: str, nonce: str, pid: int, *, gate_marker=None) -> bool:
    """Phase 1 of the launch: record the intent (the Compose launcher's PID and group); False refuses.

    One short write transaction, with no Docker call and no pipe write in
    it: the job must still be running (a cancel commits ``cancelling``
    before it signals, so a recorded cancel refuses here), its create sent
    and not yet spawned, the launch not revoked. Only after this commits may
    the caller check the daemon, cancellation and the deadline and then
    either write "go" or record the gate closed (``record_gate_closed``).
    The launcher stays in the job's process group, so the Compose plugin it
    starts does too; that group being empty is what settling an uncertain
    launch needs. ``gate_marker`` is the file the launcher creates once it
    has read "go", before Compose runs; it is recorded with the intent.
    """
    from .process import capture_process_identity
    try:
        group = os.getpgid(pid)
    except OSError:
        return False
    # The launcher's identity (start time and boot), read before the
    # transaction: a reused PID or a reboot then counts as gone.
    identity = capture_process_identity(pid)
    repository = _open(registry_path, read_only=False)
    try:
        with repository.transaction(immediate=True) as connection:
            current = _binding(connection, job_id)
            if (not _running(connection, job_id)
                    or current is None or current.get("binding") != nonce
                    or creation(connection, job_id, current)[0] != "unspawned"
                    or _for_binding(connection, job_id, REVOKED, current)):
                return False
            _insert_event(connection, job_id, CREATE_SPAWNED, {
                "binding": nonce, "pid": int(pid), "pgid": int(group),
                **({} if identity is None else {"start_identity": identity.start_identity,
                                                "boot_id": identity.host_boot_id}),
                **({} if gate_marker is None else {"gate_marker": str(gate_marker)})})
        return True
    finally:
        repository.close()


def record_gate_closed(registry_path, job_id: str, nonce: str) -> bool:
    """Phase 2, refused: record that "go" was never written for the launch intent.

    The caller writes nothing to the gate after calling this, whatever it
    returns. With the record, settlement accepts the create without Docker:
    Compose never got "go". Without it (the write failed), the launch stays
    uncertain and is settled by listing.
    """
    try:
        repository = _open(registry_path, read_only=False)
    except Exception:  # noqa: BLE001 - unrecorded: the launch stays uncertain
        return False
    try:
        with repository.transaction(immediate=True) as connection:
            current = _binding(connection, job_id)
            if (current is None or current.get("binding") != nonce
                    or creation(connection, job_id, current)[0] != "unknown"):
                return False
            _insert_event(connection, job_id, GATE_CLOSED, {"binding": nonce})
        return True
    except Exception:  # noqa: BLE001
        return False
    finally:
        repository.close()


def record_created(registry_path, job_id: str, nonce: str, container_id: str) -> bool:
    """Accept Docker's acknowledged container ID for the job's one create.

    Only while the job is running: once a cancel is recorded the child
    accepts nothing more, and settlement accounts for the create (it adopts
    the one labelled container before removing it).
    """
    repository = _open(registry_path, read_only=False)
    try:
        with repository.transaction(immediate=True) as connection:
            if not _running(connection, job_id):
                return False
            return _record_created(connection, job_id, nonce, container_id, "create")
    finally:
        repository.close()


def may_start(registry_path, job_id: str, nonce: str, container_id: str) -> bool:
    """Whether the child may start its recorded container, decided in one write transaction.

    The job must be running (a recorded cancel refuses), the binding current
    and not revoked, and ``container_id`` the create's recorded ID. A cancel
    committed after this returns True signals the start it follows.
    """
    repository = _open(registry_path, read_only=False)
    try:
        with repository.transaction(immediate=True) as connection:
            current = _binding(connection, job_id)
            return (_running(connection, job_id) and current is not None
                    and current.get("binding") == nonce
                    and not _for_binding(connection, job_id, REVOKED, current)
                    and creation(connection, job_id, current) == ("created", container_id))
    finally:
        repository.close()


def _record_created(connection, job_id, nonce, container_id, source) -> bool:
    current = _binding(connection, job_id)
    if (current is None or current.get("binding") != nonce
            or creation(connection, job_id, current)[0] != "unknown"):
        return False
    _insert_event(connection, job_id, CREATED, {"binding": nonce, "container_id": container_id,
                                                "source": source})
    return True


def _revoke(repository, job_id: str, current: dict, *, allow: str = "never_sent") -> bool:
    """Seal the launch while its create is still in state ``allow``; False once it moved on.

    ``never_sent``: no create can be sent. ``unspawned``: Compose can no
    longer be started for the create that was sent.
    """
    with repository.transaction(immediate=True) as connection:
        if creation(connection, job_id, current)[0] != allow:
            return False
        if not _for_binding(connection, job_id, REVOKED, current):
            _insert_event(connection, job_id, REVOKED, {"binding": current["binding"]})
    return True


# -- instance locks ---------------------------------------------------------

def _ensure_locks(connection) -> None:
    connection.execute(
        "CREATE TABLE IF NOT EXISTS exec_instance_locks ("
        "lock_key TEXT PRIMARY KEY, job_id TEXT NOT NULL REFERENCES jobs(job_id) ON DELETE CASCADE, "
        "acquired_at TEXT NOT NULL)")


def _locks_exist(connection) -> bool:
    return connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='exec_instance_locks'"
    ).fetchone() is not None


def _lock_holder(connection, key: str) -> str | None:
    if not _locks_exist(connection):
        return None
    row = connection.execute("SELECT job_id FROM exec_instance_locks WHERE lock_key=?",
                             (key,)).fetchone()
    return row[0] if row else None


def _row_argv(row: dict) -> list:
    for field, pick in (("submission_json", lambda value: value.get("argv")),
                        ("command_json", lambda value: value)):
        try:
            value = pick(json.loads(row.get(field) or "null") or {})
        except (TypeError, ValueError, AttributeError):
            continue
        if isinstance(value, list) and all(isinstance(item, str) for item in value):
            return value
    return []


def row_lock_key(row: dict) -> str:
    """The instance lock key of a job row: its project root and instance label.

    A local job re-enters exec with ``--in-instance --project-dir ROOT --label
    L`` (the instance it resolved); a remote job runs at its staged workspace
    root with the default label, as host-local exec there does.
    """
    argv = _row_argv(row)

    def option(name):
        if "--in-instance" in argv and name in argv[:-1]:
            return argv[argv.index(name) + 1]
        return None
    return instance_lock_key(option("--project-dir") or row["project_root"], option("--label"))


def claim_instance(connection, row: dict) -> str | None:
    """Take the instance lock for this admission, or say who holds it."""
    _ensure_locks(connection)
    key = row_lock_key(row)
    holder = _lock_holder(connection, key)
    if holder is not None and holder != row["job_id"]:
        return f"instance is busy with WordPress exec job {holder}; wait for it to finish"
    if holder is None:
        connection.execute("INSERT INTO exec_instance_locks(lock_key, job_id, acquired_at) "
                           "VALUES(?,?,?)", (key, row["job_id"], _now()))
    return None


def release_instance(connection, job_id: str) -> None:
    if _locks_exist(connection):
        connection.execute("DELETE FROM exec_instance_locks WHERE job_id=?", (job_id,))


def release_terminal_instances(connection) -> None:
    """Free the instance locks of ended or deleted jobs that keep no fence."""
    if not _locks_exist(connection):
        return
    rows = connection.execute(
        "SELECT l.job_id FROM exec_instance_locks l LEFT JOIN jobs j ON j.job_id=l.job_id "
        "WHERE j.job_id IS NULL OR j.lifecycle NOT IN ('accepted','queued','running','cancelling')"
    ).fetchall()
    for (job_id,) in rows:
        if authority_refusal(connection, job_id) is None:
            connection.execute("DELETE FROM exec_instance_locks WHERE job_id=?", (job_id,))


# -- proofs -----------------------------------------------------------------

def record_proof(repository, job_id: str, proof: dict, *, generation: int) -> bool:
    """Record a proof planned under ``generation``; False when it no longer applies."""
    with repository.transaction(immediate=True) as connection:
        if (not _valid_proof(connection, job_id, proof, _binding(connection, job_id))
                or fence_generation(connection, job_id) != generation):
            return False
        _insert_event(connection, job_id, REMOVED, proof)
    return True


def _remove(current: dict, container_id: str | None) -> dict:
    """Remove the recorded container by ID; with no ID, only check that nothing carries the label."""
    try:
        from sandbox.core import exec_label_clear, exec_remove_owned
        return dict(exec_label_clear(current) if container_id is None
                    else exec_remove_owned(current, container_id))
    except (Exception, SystemExit) as exc:  # noqa: BLE001 - proof failure, not a crash
        return {"removed_verified": False, "detail": f"{type(exc).__name__}: {str(exc)[:200]}"}


def _owned(current: dict) -> list[str] | None:
    try:
        from sandbox.core import exec_owned_containers
        return exec_owned_containers(current)
    except (Exception, SystemExit):  # noqa: BLE001 - unverifiable, keep the fence
        return None


def _identity_gone(pid, start_identity, boot_id) -> bool:
    """The recorded process no longer runs.

    Gone: its PID is absent or an unreaped zombie, or the PID now names
    another process (a different start time) or the host booted since (a
    reused PID counts as dead). With no recorded start time only the PID is
    checked; an identity that cannot be read is not proof either way, so the
    process counts as running.
    """
    if _booted_since(boot_id) or _process_gone(pid):
        return True
    if not start_identity:
        return False
    from .process import capture_process_identity
    observed = capture_process_identity(pid)
    if observed is None:
        return _process_gone(pid)
    return observed.start_identity != start_identity


def _booted_since(boot_id) -> bool:
    """The host booted since ``boot_id`` was recorded, whatever PIDs are visible now.

    Only a boot-session ID (not a legacy host name) can prove that, and an
    unreadable current boot proves nothing.
    """
    from .process import _boot_id, is_boot_session_identity
    if not is_boot_session_identity(boot_id):
        return False
    current = _boot_id(Path("/proc"))
    return is_boot_session_identity(current) and current != boot_id


def _child_gone_of(process: dict) -> bool:
    return _identity_gone(process.get("child_pid"), process.get("child_start_identity"),
                          process.get("host_boot_id"))


def _supervisor_gone_of(process: dict) -> bool:
    return _identity_gone(process.get("supervisor_pid"), process.get("supervisor_start_identity"),
                          process.get("host_boot_id"))


def _child_gone(repository, job_id: str) -> bool:
    """The job's child exited (its recorded identity, not just its PID): it can no longer start Compose."""
    return _child_gone_of(repository.snapshot(job_id).get("process") or {})


_LAUNCH_EVIDENCE = ("child_gone", "launcher_gone", "launcher_group_gone")


def _gate_marker(job_id: str, payload: dict) -> Path | None:
    path = Path(str(payload.get("gate_marker") or ""))
    return path if path.name == GATE_MARKER_NAME and path.parent.name == job_id else None


def _marker_state(marker: Path | None) -> bool | None:
    """True: the launcher read "go". False: provably not (its directory is there, the file is not).

    None for no recorded marker, or any read that is not a clear answer (an
    unreadable or missing directory, a permission error): unknown, never
    absent.
    """
    if marker is None:
        return None
    try:
        os.stat(marker.parent)
    except OSError:
        return None
    try:
        os.stat(marker)
    except FileNotFoundError:
        return False
    except OSError:
        return None
    return True


def _launcher_info(connection, job_id: str, current: dict | None, process: dict) -> dict:
    """The recorded launcher: PID, group, start identity, boot, and gate marker."""
    spawned = _for_binding(connection, job_id, CREATE_SPAWNED, current)
    payload = spawned[-1][1] if spawned else {}
    pid, group = _launcher(connection, job_id, current, child_pgid=process.get("child_pgid"))
    return {"pid": pid, "pgid": group, "start_identity": payload.get("start_identity"),
            # A spawn recorded before the launcher's own boot was falls back to
            # the boot recorded with the job's processes.
            "boot_id": payload.get("boot_id") or process.get("host_boot_id"),
            "marker": _gate_marker(job_id, payload)}


def _launcher_gone_of(info: dict) -> bool:
    return _identity_gone(info["pid"], info["start_identity"], info["boot_id"])


def _launcher_group_gone_of(info: dict) -> bool:
    """A reboot ends the group; within one boot only an empty group counts (any member keeps it)."""
    return _booted_since(info["boot_id"]) or _group_gone(info["pgid"])


def _launch_evidence(repository, job_id: str, current: dict) -> dict:
    """Whether an uncertain launch is over and whether Compose ever got "go".

    The child (the only writer of "go"), the Compose launcher (by its
    recorded identity) and its whole process group must be gone, read
    first. ``gate_opened``: whether the launcher's durable marker exists (it
    is created and synced after "go" is read and before Compose runs); None
    when no marker was recorded or the read was not a clear answer.
    """
    process = repository.snapshot(job_id).get("process") or {}
    with repository.transaction() as connection:
        info = _launcher_info(connection, job_id, current, process)
    return {"child_gone": _child_gone_of(process), "launcher_gone": _launcher_gone_of(info),
            "launcher_group_gone": _launcher_group_gone_of(info),
            "gate_opened": _marker_state(info["marker"])}


def _launcher(connection, job_id: str, current: dict | None, child_pgid=None) -> tuple:
    """The recorded Compose launcher's ``(pid, pgid)``.

    A spawn recorded before the group was (69700529) carries only the PID;
    that launcher ran in the child's process group (the gate never starts a
    new session), so the child's recorded group stands in for it.
    """
    spawned = _for_binding(connection, job_id, CREATE_SPAWNED, current)
    payload = spawned[-1][1] if spawned else {}
    group = payload.get("pgid")
    if group is None and payload.get("pid") is not None:
        group = child_pgid
    return payload.get("pid"), group


def _group_gone(pgid) -> bool:
    """No process is left in the group (a zombie or any reuse of the number counts as present)."""
    if type(pgid) is not int or pgid <= 1:
        return False
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return True
    except OSError:
        return False
    return False


def _attempt(repository, job_id: str, current: dict, retry_seconds: float | None) -> bool:
    """Record a Docker attempt before any probe; False when one ran within ``retry_seconds``."""
    with repository.transaction(immediate=True) as connection:
        attempt = _last(connection, job_id, ATTEMPT)
        if (retry_seconds is not None and attempt is not None
                and time.time() - float(attempt[1].get("at") or 0) < retry_seconds):
            return False
        _insert_event(connection, job_id, ATTEMPT, {"binding": current["binding"], "at": time.time()})
    return True


def resolve(repository, job_id: str, *, retry_seconds: float | None = None,
            expected: tuple | None = None) -> dict:
    """Account for the job's one create and record its proof; hold ``settling`` first.

    Returns ``{"status": "proven" | "unverified" | "skipped" | "waiting" | "changed", ...}``.

    These never reached Docker and are proven from the registry and the
    processes: never sent (the launch is revoked, so none can follow); sent
    but no launch intent, with the child gone (revoked, so "go" can no longer
    be written); the gate recorded closed after the intent; an intent with
    no gate record whose launcher and its group are gone without having
    created its marker (it never read "go"). Docker is listed once, best
    effort: a labelled container it lists holds the job (it is not the
    job's to remove), an engine that does not answer does not.
    ``waiting``: the create was sent and the child that may still record
    its intent runs.

    Otherwise the Docker attempt is recorded before any probe, and
    ``retry_seconds`` skips a job whose last attempt is more recent. Created:
    the recorded ID is removed and must no longer exist. Unknown (Compose
    may have run): one labelled container is adopted (its ID recorded) and
    then removed; anything else, an empty listing included, stays
    unverified, since a create can land after the listing.

    ``expected`` is the ``(create, container)`` a plan was made from (its
    digest confirmed). The first observation of any other state returns
    ``changed`` (``waiting`` while the child runs), with nothing adopted,
    removed or recorded.
    """
    changed = {"status": "changed", "reason": "the job's create moved on since the plan; plan again"}

    def diverged(state):
        if not _child_gone(repository, job_id):
            return {"status": "waiting", "create": state, "reason": (
                "the job's create moved on since the plan and its child still runs")}
        return {**changed, "create": state}

    with repository.transaction() as connection:
        current = _binding(connection, job_id)
        generation = fence_generation(connection, job_id)
        state, container_id = creation(connection, job_id, current)
    if current is None:
        return {"status": "unverified", "reason": "the job recorded no binding"}
    if expected is not None and (state, container_id) != tuple(expected):
        return diverged(state)
    if state == "never_sent" and not _revoke(repository, job_id, current):
        # The child sent its create first.
        with repository.transaction() as connection:
            state, container_id = creation(connection, job_id, current)
        if expected is not None:
            return diverged(state)
    if state == "unspawned":
        # One liveness check, then the seal decides: a child that records its
        # intent meanwhile makes the seal fail.
        if not _child_gone(repository, job_id):
            return {"status": "waiting", "create": state, "reason": (
                "the create was sent and the job's child, which may still start Compose, runs")}
        if not _revoke(repository, job_id, current, allow="unspawned"):
            return changed if expected is not None else {
                "status": "unverified", "reason": "the job's create moved on; plan again"}
    sources = {"never_sent": "create_never_sent", "unspawned": "create_never_issued",
               "gate_closed": "gate_closed"}
    evidence = None
    if state == "unknown":
        evidence = _launch_evidence(repository, job_id, current)
        if all(evidence[name] for name in _LAUNCH_EVIDENCE) and evidence["gate_opened"] is False:
            # The launcher is gone and never created its marker: it never
            # read "go", so Compose never ran.
            sources["unknown"] = "gate_unopened"
    if state in sources:
        # Never reached Docker: proven from the registry and the processes.
        # Docker is asked once, best effort, only to catch a container that
        # carries the label anyway (not the job's to remove); an engine that
        # does not answer does not hold the job.
        listed = _owned(current)
        if listed:
            return {"status": "unverified", "create": state, "containers": listed, "reason": (
                f"{len(listed)} container(s) carry the job's label though its create never "
                "reached Docker; they are not the job's to remove")}
        proof = {"binding": current["binding"], "removed_verified": True, "source": sources[state],
                 **({"evidence": evidence} if state == "unknown" else {})}
        if not record_proof(repository, job_id, proof, generation=generation):
            return {"status": "unverified", "reason": "the job's create or fence changed; plan again"}
        return {"status": "proven", "proof": proof}
    # Recorded only once the job goes on to Docker.
    if not _attempt(repository, job_id, current, retry_seconds):
        return {"status": "skipped", "reason": "a Docker check ran recently"}
    if state == "unknown":
        # Compose may have run: only a container Docker lists settles it. An
        # empty listing proves nothing, since a create can land after it.
        owned = _owned(current)
        if owned is None or len(owned) != 1:
            return {"status": "unverified", "create": "unknown", "evidence": evidence, "reason": (
                "the container create's outcome is unknown (Compose may have been released, no "
                "container ID recorded)" + ("" if owned is None else
                                            f"; {len(owned)} labelled container(s) listed"))}
        # Record the ID before anything is removed: it is the only evidence.
        # The adoption is refused when the create moved on meanwhile.
        with repository.transaction(immediate=True) as connection:
            adopted = _record_created(connection, job_id, current["binding"], owned[0], "adopted")
            if not adopted:
                state = creation(connection, job_id, current)[0]
        if not adopted:
            # The child recorded the ID first: report what it moved to.
            return diverged(state)
        container_id = owned[0]
    check = _remove(current, container_id)
    if check.get("removed_verified") is not True:
        return {"status": "unverified", "reason": check.get("detail"), "check": check,
                "create": state, "container_id": container_id}
    proof = {"binding": current["binding"], "removed_verified": True, "source": "docker",
             "container_id": container_id}
    if not record_proof(repository, job_id, proof, generation=generation):
        return {"status": "unverified", "reason": "the job's fence changed; plan again"}
    return {"status": "proven", "proof": proof}


def discard_override(repository, job_id: str) -> None:
    """Delete the generated Compose file the job's create used; it holds resolved environment."""
    with contextlib.suppress(Exception):
        with repository.transaction() as connection:
            sent = _events(connection, job_id, CREATE_SENT)
        for _sequence, payload in sent:
            path = Path(str(payload.get("override") or ""))
            if path.name == OVERRIDE_NAME and path.parent.name == job_id:
                path.unlink(missing_ok=True)


def _process_gone(pid) -> bool:
    """The PID is absent, or an exited process its launcher never reaped.

    A supervisor launched by a long-lived process (an MCP server, a test)
    stays a zombie of that process; it runs nothing.
    """
    from .process import process_absence_proven
    if type(pid) is not int or pid <= 1:
        return False
    if process_absence_proven(pid):
        return True
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(") ", 1)[1][:1]
    except (OSError, IndexError):
        return False
    return state == "Z"


# -- fence and settlement ---------------------------------------------------

@contextlib.contextmanager
def settling(repository, job_id: str):
    """Serialize settlement of one job across processes."""
    folder = Path(repository.path).parent / "exec-settle"
    folder.mkdir(mode=0o700, exist_ok=True)
    descriptor = os.open(folder / f"{job_id}.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)


def mark_unverified(repository, job_id: str, detail: dict, *, exit_code=None) -> bool:
    """Fence an active job and record why, without ending it; False if it already ended.

    The registry refuses a terminal state behind the fence and the lease
    reaper skips fenced jobs, so the lease stays held.
    """
    # Under the job's gate lock (no "go" can be written mid-fence); a lock
    # that cannot be had in time does not stop the fence, which only holds.
    with contextlib.ExitStack() as stack:
        with contextlib.suppress(TimeoutError):
            stack.enter_context(gate_locked(repository, job_id))
        with repository.transaction(immediate=True) as connection:
            return _fence(connection, job_id, detail, exit_code=exit_code)


def _fence(connection, job_id: str, detail: dict, *, exit_code=None) -> bool:
    row = connection.execute("SELECT lifecycle FROM jobs WHERE job_id=?", (job_id,)).fetchone()
    if row is None or row[0] not in _ACTIVE:
        return False
    fence = _last(connection, job_id, FENCE)
    current = _binding(connection, job_id)
    newer = (fence is None or any(sequence > fence[0]
                                  for sequence in _proofs(connection, job_id, current)))
    if newer:
        _insert_event(connection, job_id, FENCE, {
            "owned_work_stopped": False, "stop_error": None,
            "termination_reason": CLEANUP_REASON, **detail})
    connection.execute(
        "UPDATE jobs SET lifecycle='cancelling', termination_reason=?, health='orphaned', "
        "result_json=?, exit_code=COALESCE(?, exit_code), updated_at=? "
        "WHERE job_id=? AND lifecycle IN ('running','cancelling')",
        (CLEANUP_REASON, json.dumps(detail, sort_keys=True), exit_code, _now(), job_id))
    return True


def _waiting(connection, job_id: str, current: dict | None, child_alive: bool) -> bool:
    """Database only: the create is sent and unspawned, and the caller saw the child alive."""
    return (child_alive and current is not None
            and creation(connection, job_id, current)[0] == "unspawned")


def waiting_on_child(repository, job_id: str) -> bool:
    """The create was sent but not spawned and the job's child, which may still start Compose, runs.

    Database and one process check only. Such a job is waiting, not lost:
    nothing fences it until the child is gone.
    """
    with contextlib.suppress(Exception):
        alive = not _child_gone(repository, job_id)
        with repository.transaction() as connection:
            return _waiting(connection, job_id, _binding(connection, job_id), alive)
    return False


def hold_unresolved(repository, job_id: str) -> None:
    """A bound job whose supervisor is lost: report it cancelling, keep its lease.

    Database only, so status reads stay fast; ``sb job-reconcile`` proves
    the container gone later. The create check and the fence are one write
    transaction, so the child cannot record its create between them: a job
    waiting on its live child is left alone, and once fenced (cancelling) the
    child's next step refuses. The child's liveness is read before that
    transaction (no process probe runs inside it); a child that dies in
    between only leaves the job for the next pass.
    """
    with contextlib.suppress(Exception):
        alive = not _child_gone(repository, job_id)
        with gate_locked(repository, job_id), \
                repository.transaction(immediate=True) as connection:
            current = _binding(connection, job_id)
            if current is not None and not _waiting(connection, job_id, current, alive):
                _fence(connection, job_id, {"reason": "supervisor_lost"})


def hold_if_lost(repository, job_id: str) -> None:
    """``hold_unresolved`` for an active bound job whose recorded supervisor is gone.

    Database and one ``kill(pid, 0)`` only. Covers a supervisor that died
    before it published its child, which the health classifier reports as
    still launching.
    """
    with contextlib.suppress(Exception):
        with repository.transaction() as connection:
            row = connection.execute("SELECT kind, lifecycle, termination_reason FROM jobs "
                                     "WHERE job_id=?", (job_id,)).fetchone()
        if (row is None or row[0] not in BOUND_KINDS or row[1] not in _ACTIVE
                or (row[1] == "cancelling" and row[2] == CLEANUP_REASON)):
            return
        if _supervisor_gone_of(repository.snapshot(job_id).get("process") or {}):
            hold_unresolved(repository, job_id)


def _release_evidence(repository, job_id: str, plan: dict) -> dict:
    """What an operator's release of an unknown create rests on, read now.

    The processes come first: the supervisor, the child, the Compose launcher
    (by its recorded identity) and its whole process group must be gone
    before Docker is asked anything. That cannot prove a Compose client that
    left the launcher's group (``setsid``) is gone, nor a request the daemon
    already accepted; see ``LIVE_CLIENT_RISK``.
    """
    process = repository.snapshot(job_id).get("process") or {}
    with repository.transaction() as connection:
        info = _launcher_info(connection, job_id, _binding(connection, job_id), process)
    evidence = {"supervisor_gone": _supervisor_gone_of(process),
                "child_gone": _child_gone_of(process),
                "launcher_gone": _launcher_gone_of(info),
                "launcher_group_gone": _launcher_group_gone_of(info),
                "daemon_answers": None, "socket_replaced": None, "labelled_containers": None}
    if not all(evidence[name] for name in ("supervisor_gone", "child_gone", "launcher_gone",
                                           "launcher_group_gone")):
        return evidence
    current = binding(repository, job_id)
    socket = owned = None
    with contextlib.suppress(Exception, SystemExit):
        from sandbox.core import exec_owned_containers, exec_socket
        socket = exec_socket(current, strict=False)
        owned = None if socket is None else exec_owned_containers(current, socket=socket)
    evidence.update({"daemon_answers": socket is not None,
                     "socket_replaced": None if socket is None else socket != current.get("socket_id"),
                     "labelled_containers": None if owned is None else len(owned)})
    return evidence


def _release_problem(evidence: dict) -> str | None:
    missing = [name for name in ("supervisor_gone", "child_gone", "launcher_gone",
                                 "launcher_group_gone", "daemon_answers")
               if evidence.get(name) is not True]
    if evidence.get("labelled_containers") != 0:
        missing.append("no_labelled_container")
    return None if not missing else "release evidence does not hold: " + ", ".join(missing)


def _plan(repository, job_id: str, *, release_reason: str | None = None
          ) -> tuple[dict | None, str | None]:
    snapshot = repository.snapshot(job_id)
    if snapshot.get("kind") not in BOUND_KINDS:
        return None, "the job is not a WordPress exec job"
    process = snapshot.get("process") or {}
    with repository.transaction() as connection:
        current = _binding(connection, job_id)
        authorized = _authorized(connection, job_id, current)
        generation = fence_generation(connection, job_id)
        refusal = authority_refusal(connection, job_id)
        state, container_id = creation(connection, job_id, current)
        launcher, launcher_group = _launcher(connection, job_id, current,
                                             child_pgid=process.get("child_pgid"))
    if current is None:
        return None, "the job recorded no container binding"
    plan = {"job_id": job_id, "kind": snapshot["kind"], "lifecycle": snapshot["lifecycle"],
            "binding": current["binding"], "container": container_id, "create": state,
            "daemon_id": current.get("daemon_id"), "socket": current.get("socket"),
            "authorized": authorized, "generation": generation, "fenced": refusal is not None,
            "supervisor_pid": process.get("supervisor_pid"),
            "supervisor_start_identity": process.get("supervisor_start_identity"),
            "child_pid": process.get("child_pid"), "launcher_pid": launcher,
            "launcher_pgid": launcher_group}
    if snapshot["lifecycle"] not in _ACTIVE:
        return plan, None if refusal is None else "the job is terminal but still fenced"
    if not _supervisor_gone_of(process):
        return plan, "the job's supervisor is still running; wait for it or cancel the job"
    if release_reason is not None:
        if state != "unknown":
            return plan, ("--release-unknown-create applies only to a create whose outcome is "
                          f"unknown; this job's create is {state}")
        evidence = _release_evidence(repository, job_id, plan)
        plan["release"] = {"reason": release_reason, "evidence": evidence}
        problem = _release_problem(evidence)
        if problem is not None:
            return plan, problem
    return plan, None


def digest(plan: dict) -> str:
    return "sha256:" + hashlib.sha256(json.dumps(
        plan, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _actor() -> str:
    import getpass
    try:
        user = getpass.getuser()
    except Exception:  # noqa: BLE001 - no login name; the UID still identifies the actor
        user = f"uid:{os.getuid()}"
    sudo = os.environ.get("SUDO_USER")
    return f"{sudo} (as {user})" if sudo and sudo != user else user


def _operator_release(repository, job_id: str, plan: dict) -> dict:
    """Record an operator's release of an unknown create, on the evidence in ``plan``."""
    import socket as socket_module
    release = plan["release"]
    proof = {"binding": plan["binding"], "removed_verified": True, "source": "operator_release",
             "actor": _actor(), "host": socket_module.gethostname(), "reason": release["reason"],
             "evidence": release["evidence"]}
    if not record_proof(repository, job_id, proof, generation=plan["generation"]):
        return {"status": "unverified", "reason": "the job's fence changed; plan again"}
    return {"status": "proven", "proof": proof}


def settle(repository, job_id: str, *, scheduler=None, expected_plan: str | None = None,
           retry_seconds: float | None = None, release_reason: str | None = None) -> dict:
    """Account for a supervisor-less job's container, then end it and free its lease.

    Serialized per job. Unproven: the job is fenced with the reason recorded
    and keeps its lease. ``release_reason``: an operator releases an unknown
    create on the plan's evidence instead.
    """
    from .models import Lifecycle
    with settling(repository, job_id):
        plan, problem = _plan(repository, job_id, release_reason=release_reason)
        if plan is None or problem is not None:
            return {"ok": False, "job_id": job_id, "status": "refused", "reason": problem}
        if plan["lifecycle"] not in _ACTIVE:
            return {"ok": True, "job_id": job_id, "status": "already_settled"}
        if expected_plan is not None and digest(plan) != expected_plan:
            return {"ok": False, "job_id": job_id, "status": "refused",
                    "reason": "the job changed since the plan; plan again"}
        # The state acted on is the state planned (and, with a confirm, the
        # state whose digest matched): a create that moved on meanwhile is
        # left for the next plan.
        outcome = (resolve(repository, job_id, retry_seconds=retry_seconds,
                           expected=(plan["create"], plan["container"]))
                   if release_reason is None else _operator_release(repository, job_id, plan))
        if outcome["status"] in {"waiting", "changed"}:
            # The live child may still read its Compose file; leave it, and
            # record nothing against the job.
            return {"ok": False, "job_id": job_id, **outcome}
        discard_override(repository, job_id)
        if outcome["status"] == "skipped":
            return {"ok": False, "job_id": job_id, **outcome}
        if outcome["status"] != "proven":
            mark_unverified(repository, job_id, {"binding": plan["binding"],
                                                 "reason": outcome.get("reason")})
            return {"ok": False, "job_id": job_id, **outcome}
        repository.transition(job_id, Lifecycle.INTERRUPTED, termination_reason=RECONCILED_REASON,
            output_completeness="partial", expected_lifecycles=frozenset(_ACTIVE),
            result_json=json.dumps({"reconciled": True, "owned_work_stopped": True,
                                    "proof": outcome["proof"]["source"]}, sort_keys=True))
        if scheduler is not None:
            scheduler.release(job_id)
        else:
            repository.release_leases(job_id)
    return {"ok": True, "job_id": job_id, "status": "released", "container": outcome["proof"].get(
        "container_id"), "proof": outcome["proof"]["source"]}


def reconcile_active(repository, *, scheduler=None, retry_seconds: float | None = None,
                     limit: int = 200) -> list[str]:
    """Settle up to ``limit`` active WordPress exec jobs whose supervisor is gone.

    A bounded background step run by ``sb job-reconcile``, never by status
    reads or service startup. Only jobs that reach Docker count toward
    ``limit``: one whose supervisor or child still runs, or whose last
    Docker attempt is more recent than ``retry_seconds`` (checked under the
    job's lock), is passed over.
    """
    retry_seconds = RETRY_SECONDS if retry_seconds is None else retry_seconds
    with repository.transaction() as connection:
        rows = connection.execute(
            "SELECT job_id FROM jobs WHERE kind IN ({}) AND lifecycle IN (?,?) "
            "ORDER BY updated_at, job_id".format(",".join("?" * len(BOUND_KINDS))),
            (*sorted(BOUND_KINDS), *_ACTIVE)).fetchall()
    released, attempted = [], 0
    for (job_id,) in rows:
        if attempted >= max(0, int(limit)):
            break
        try:
            result = settle(repository, job_id, scheduler=scheduler, retry_seconds=retry_seconds)
        except ValueError:
            continue
        if result.get("status") in {"refused", "skipped", "already_settled", "waiting", "changed"}:
            continue
        attempted += 1
        if result.get("status") == "released":
            released.append(job_id)
            from sandbox.application.workspace_service import finalize_terminal_workspace
            with contextlib.suppress(Exception):
                finalize_terminal_workspace(repository, job_id, None)
    return released


def reconcile_into(result: dict, service, *, limit: int = 200) -> dict:
    """Run ``reconcile_active`` after a global reconcile; add what it released."""
    repository = getattr(service, "repository", None)
    if repository is not None and isinstance(result, dict):
        try:
            released = reconcile_active(repository, scheduler=getattr(service, "scheduler", None),
                                        limit=limit)
        except Exception:  # noqa: BLE001 - the next reconcile retries
            released = []
        result.setdefault("interrupted", []).extend(released)
    return result


LIVE_CLIENT_RISK = (
    "the release cannot prove that every Compose client of this create is gone: one that "
    "left the launcher's process group (for example with setsid), or a request the daemon "
    "already accepted, can still create the container after the listing, and nothing would "
    "then hold it; pass --accept-live-client-risk to release anyway")


def recovery(repository, job_id: str, *, confirm: bool = False,
             expected_plan: str | None = None, release_unknown_create: bool = False,
             reason: str | None = None, accept_live_client_risk: bool = False) -> dict:
    """``sb job-reconcile --job-id`` for a WordPress exec job: plan, then confirm.

    With ``release_unknown_create`` and a ``reason``, the plan also gathers
    the evidence an operator's release of an unknown create needs, and the
    confirm records it with the actor. That evidence cannot rule out a live
    Compose client outside the launcher's group, so the release also needs
    ``accept_live_client_risk`` (``LIVE_CLIENT_RISK``).
    """
    if release_unknown_create and (not isinstance(reason, str) or not reason.strip()
                                   or len(reason) > 500):
        return {"ok": False, "job_id": job_id, "status": "refused",
                "reason": "--release-unknown-create needs --reason (1-500 characters)"}
    if release_unknown_create and accept_live_client_risk is not True:
        return {"ok": False, "job_id": job_id, "status": "refused", "reason": LIVE_CLIENT_RISK,
                "code": "live_client_risk_not_accepted"}
    release_reason = reason.strip() if release_unknown_create else None
    plan, problem = _plan(repository, job_id, release_reason=release_reason)
    if plan is None:
        return {"ok": False, "job_id": job_id, "status": "refused", "reason": problem}
    plan_digest = digest(plan)
    result = {"ok": problem is None, "job_id": job_id, "container": plan["container"],
              "create": plan["create"], "plan_digest": plan_digest, "lifecycle": plan["lifecycle"],
              "fenced": plan["fenced"], "authorized": plan["authorized"],
              "status": "refused" if problem else "planned", "requires_confirm": problem is None,
              **({"release": plan["release"]} if "release" in plan else {})}
    if problem is not None:
        result["reason"] = problem
        return result
    if plan["lifecycle"] not in _ACTIVE:
        return {**result, "status": "already_settled", "requires_confirm": False}
    if not confirm:
        return result
    if expected_plan != plan_digest:
        return {**result, "ok": False, "status": "refused",
                "reason": "the job changed since the plan; plan again"}
    outcome = settle(repository, job_id, expected_plan=plan_digest, release_reason=release_reason)
    if outcome.get("status") == "released":
        from sandbox.application.workspace_service import finalize_terminal_workspace
        with contextlib.suppress(Exception):
            finalize_terminal_workspace(repository, job_id, None)
    return {**result, **outcome, "requires_confirm": False}
