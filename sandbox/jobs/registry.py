"""SQLite-backed durable job repository."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import stat
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, TYPE_CHECKING

from sandbox.services.redaction import require_safe_argv

from ._trace_snapshot import SnapshotBudget, SnapshotMissing, read_connection
from .exec_reaper import release_instance
from .models import Health, JobSubmission, Lifecycle, new_job_id, validate_job_id, validate_transition
from .stop_recovery import uncertain_stops

if TYPE_CHECKING:
    from .credential_operations import CredentialOperationRepository


SCHEMA_VERSION = 7
MAX_SUBMISSION_SNAPSHOT_BYTES = 65_536
MAX_SUBMISSION_ITEMS = 256
MAX_SUBMISSION_TEXT = 4_096
MAX_DIFFERENCE_DETAIL = 2_048
_INITIALIZATION_LOCK = threading.Lock()


class JobRepositoryError(RuntimeError):
    pass


class RequestIdConflict(JobRepositoryError):
    pass


class JobTransitionConflict(JobRepositoryError):
    """The job moved on since the caller looked; nothing was changed."""


class JobNotFound(JobRepositoryError):
    """No job with this id in the ledger that was asked."""

    error_code = "job_not_found"
    retryable = False


def _job_not_found(job_id: str) -> JobNotFound:
    return JobNotFound(f"job {job_id!r} was not found in the job ledger of this machine; "
                       "`sb job-list` shows its jobs, and --remote NAME asks a server")


class JobSubmissionTooLarge(ValueError):
    """The command and its metadata do not fit the durable job record."""

    error_code = "job_submission_too_large"
    retryable = False

    def __init__(self, problem: str) -> None:
        super().__init__(f"{problem}. Put the script in a file in the project and run that file")


def require_submission_argv_size(argv) -> None:
    """Refuse a command whose text alone exceeds the durable job record.

    Counted as the record stores it, without the punctuation between arguments,
    so a command that is refused here can never be accepted.
    """
    size = sum(len(json.dumps(value)) - 2 for value in argv)
    if size > MAX_SUBMISSION_SNAPSHOT_BYTES:
        raise JobSubmissionTooLarge(
            f"the job command is too long: {size} bytes, limit {MAX_SUBMISSION_SNAPSHOT_BYTES}")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def read_delivery_job_evidence(path: str | Path, job_id: str) -> dict:
    """Read one retained job through a closed, payload-free owner projection.

    Project root is an internal binding, never a public display reference.
    No repository constructor, reconciliation or lifecycle writer is invoked.
    """
    result = {"schema_version": 1, "state": "missing", "reason": "job_missing",
              "job": None, "process": None, "submitted": None}
    try:
        validate_job_id(job_id)
    except ValueError:
        return {**result, "state": "partial", "reason": "job_identity_invalid"}
    budget = SnapshotBudget()
    job_fields = ("job_id", "request_id", "request_digest", "project_root", "project_identity",
                  "target_kind", "remote_name", "workspace_id", "lifecycle", "source_identity",
                  "source_commit", "source_dirty_digest", "accepted_at", "started_at", "finished_at")
    process_fields = ("host_boot_id", "child_pid", "child_pgid", "child_start_identity", "recorded_at")
    connection = None
    try:
        connection = read_connection(path, budget=budget, rows=(
            ("schema_meta", "key", "schema_version"), ("jobs", "job_id", job_id),
            ("process_identities", "job_id", job_id)))
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only=ON")
        connection.execute("BEGIN")
        schema = connection.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone()
        budget.check()
        if schema is None or schema[0] != "7":
            return {**result, "state": "unsupported", "reason": "job_schema_unsupported"}
        # CASE prevents oversized persisted strings from entering the projection.
        def selection(fields):
            return ",".join(f'CASE WHEN "{field}" IS NULL OR length("{field}") <= 4096 THEN "{field}" ELSE \'__delivery_invalid__\' END AS "{field}"'
                            for field in fields)
        job = connection.execute(f"SELECT {selection(job_fields)} FROM jobs WHERE job_id=? LIMIT 1", (job_id,)).fetchone()
        budget.check()
        if job is None:
            return result
        process = connection.execute(f"SELECT {selection(process_fields)} FROM process_identities WHERE job_id=? LIMIT 1", (job_id,)).fetchone()
        budget.check()
        paths = {"version": "$.version", "request_id": "$.request_id",
                 "project_root": "$.project_root", "project_identity": "$.project_identity",
                 "source_identity": "$.source.identity", "source_commit": "$.source.commit",
                 "source_dirty_digest": "$.source.dirty_digest", "target_kind": "$.target_kind",
                 "remote_name": "$.remote_name"}
        expressions = []
        for field, pointer in paths.items():
            expression = f"json_extract(submission_json, '{pointer}')"
            expressions.append(f'CASE WHEN {expression} IS NULL OR length({expression}) <= 4096 THEN {expression} ELSE \'__delivery_invalid__\' END AS "{field}"')
        submitted = connection.execute(
            f"SELECT {','.join(expressions)} FROM jobs WHERE job_id=? AND json_valid(submission_json) AND length(submission_json)<=65536 AND json_type(submission_json, '$.version')='integer' LIMIT 1",
            (job_id,)).fetchone()
        budget.check()
        for row in (job, process, submitted):
            if row is not None and any(isinstance(value, str) and (
                    value == "__delivery_invalid__" or "\x00" in value or len(value.encode()) > 4096)
                    for value in row):
                return {**result, "state": "partial", "reason": "job_evidence_invalid"}
        budget.check()
        return {**result, "state": "known" if process else "partial",
                "reason": None if process else "child_identity_missing", "job": dict(job),
                "process": dict(process) if process else None,
                "submitted": dict(submitted) if submitted else None}
    except SnapshotMissing:
        return result
    except (sqlite3.Error, OSError, ValueError):
        return {**result, "state": "partial", "reason": "job_evidence_unavailable"}
    finally:
        if connection is not None:
            connection.close()


def read_trace_job_evidence(path, job_id, *, role, request_id, control_root_digest,
                            control_source_commit, submission_digest=None, budget):
    """Validate a fixed worker submission privately; return no argv, env or paths."""
    import hashlib
    def digest(value):
        payload = json.dumps(value, sort_keys=True, ensure_ascii=False,
                             separators=(",", ":"), allow_nan=False).encode()
        return "sha256:" + hashlib.sha256(payload).hexdigest()
    empty = {"schema_version": 1, "state": "partial", "reason": "job_binding_missing",
             "job": None, "submission": None}
    validate_job_id(job_id)
    if (role not in {'prepare_job', 'activation_job'} or
            not isinstance(request_id, str) or re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,255}', request_id) is None or
            not isinstance(control_root_digest, str) or re.fullmatch(r'sha256:[0-9a-f]{64}', control_root_digest) is None or
            not isinstance(control_source_commit, str) or re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', control_source_commit) is None):
        return {**empty, 'reason': 'job_binding_invalid'}
    budget.check()
    connection = None
    try:
        connection = read_connection(path, budget=budget, rows=(
            ("schema_meta", "key", "schema_version"), ("jobs", "job_id", job_id)))
        connection.row_factory = sqlite3.Row
        connection.set_progress_handler(lambda: int(budget.expired), 1000)
        connection.execute("PRAGMA query_only=ON")
        connection.execute("BEGIN")
        version = connection.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone()
        if version is None or version[0] != str(SCHEMA_VERSION):
            return {**empty, "reason": "job_schema_unsupported"}
        fields = ("job_id", "request_id", "project_root", "project_identity", "source_commit", "source_identity", "source_dirty_digest",
                  "target_kind", "remote_name", "lifecycle", "exit_code", "accepted_at",
                  "started_at", "finished_at", "output_completeness")
        selection = ','.join('CASE WHEN length(CAST("%s" AS BLOB))<=4096 OR "%s" IS NULL '
                             'THEN "%s" ELSE NULL END AS "%s"' % (f, f, f, f) for f in fields)
        row = connection.execute('SELECT ' + selection +
            ',CASE WHEN length(CAST(submission_json AS BLOB))<=65536 THEN submission_json ELSE NULL END AS submission_json '
            ',CASE WHEN length(CAST(command_json AS BLOB))<=65536 THEN command_json ELSE NULL END AS command_json '
            'FROM jobs WHERE job_id=? LIMIT 1', (job_id,)).fetchone()
        budget.check()
        if row is None:
            return {**empty, "state": "missing", "reason": "job_missing"}
        if row['submission_json'] is None or row['command_json'] is None:
            return empty
        snapshot = json.loads(row['submission_json'])
        command = json.loads(row['command_json'])
        budget.check()
        phase = {"prepare_job": "prepare", "activation_job": "activate"}.get(role)
        root = row['project_root']
        if not isinstance(root, str) or not Path(root).is_absolute():
            return empty
        root_digest = "sha256:" + hashlib.sha256(root.encode()).hexdigest()
        source = snapshot.get('source', {}) if isinstance(snapshot, dict) else {}
        argv = snapshot.get('argv') if isinstance(snapshot, dict) else None
        # The final private state directory is retained as part of command_digest.
        # It must be an absolute directory; it is never read by this query.
        valid_command = (phase is not None and isinstance(argv, list) and len(argv) == 5
            and all(isinstance(arg, str) and 0 < len(arg.encode()) <= 4096 and chr(0) not in arg for arg in argv)
            and Path(argv[0]).is_absolute() and Path(argv[0]).name in {'node', 'node.exe'}
            and argv[1] == str(Path(root) / 'node_modules/tsx/dist/cli.mjs')
            and argv[2] == str(Path(root) / 'scripts/hosted-deployment/worker.ts')
            and argv[3] == phase and Path(argv[4]).is_absolute() and argv == command)
        if (not valid_command or snapshot.get('version') != 1 or
                request_id != row['request_id'] or snapshot.get('request_id') != request_id or
                not request_id.endswith('-' + phase) or root_digest != control_root_digest or
                snapshot.get('project_root') != root or
                snapshot.get('project_identity') != row['project_identity'] or
                row['source_commit'] != control_source_commit or source.get('commit') != control_source_commit or
                source.get('identity') != row['source_identity'] or row['source_identity'] is None or
                source.get('dirty_digest') is not None or row['source_dirty_digest'] is not None or row['target_kind'] != 'local' or
                snapshot.get('target_kind') != 'local' or row['remote_name'] is not None or
                snapshot.get('remote_name') is not None):
            return {**empty, "state": "conflicting", "reason": "job_binding_mismatch"}
        command_digest = digest(argv)
        binding = {'domain': 'lenzora-hosted-job-submission-v1', 'role': role,
                   'request_id': request_id, 'control_root_digest': root_digest,
                   'control_source_commit': control_source_commit, 'command_digest': command_digest}
        computed = digest(binding)
        if submission_digest is not None and submission_digest != computed:
            return {**empty, "state": "conflicting", "reason": "job_binding_mismatch"}
        for field in ('job_id', 'request_id', 'project_identity', 'source_identity'):
            value = row[field]
            if (not isinstance(value, str) or
                    re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}', value) is None):
                return {**empty, 'reason': 'job_evidence_invalid'}
        for field in ('accepted_at', 'started_at', 'finished_at'):
            value = row[field]
            if value is not None and (not isinstance(value, str) or len(value) > 64 or
                    re.fullmatch(r'[0-9TZ:+.\-]+', value) is None):
                return {**empty, 'reason': 'job_evidence_invalid'}
        if row['output_completeness'] not in {'active', 'complete', 'partial', 'missing', 'write_failed', 'storage_pressure', 'unknown'}:
            return {**empty, 'reason': 'job_evidence_invalid'}
        lifecycle, exit_code = row['lifecycle'], row['exit_code']
        if (lifecycle not in {item.value for item in Lifecycle} or
                (lifecycle == 'succeeded' and exit_code != 0) or
                (lifecycle == 'failed' and exit_code in (None, 0)) or
                (lifecycle in {'accepted', 'queued', 'running', 'cancelling'} and exit_code is not None)):
            return {**empty, "reason": "job_terminal_invalid"}
        job = {field: row[field] for field in fields if field not in {'project_root', 'remote_name', 'target_kind'}}
        job['project_root_digest'] = root_digest
        budget.check()
        return {**empty, 'state': 'known', 'reason': None, 'job': job,
                'submission': {'role': role, 'request_id': request_id,
                    'control_root_digest': root_digest, 'control_source_commit': control_source_commit,
                    'command_digest': command_digest, 'submission_digest': computed}}
    except SnapshotMissing:
        budget.check()
        return {**empty, "state": "missing", "reason": "job_missing"}
    except (sqlite3.Error, ValueError, TypeError, OSError):
        budget.check()
        return {**empty, "reason": "job_evidence_unavailable"}
    finally:
        if connection is not None:
            connection.close()


# Rows read_resource_index returns at most. The reclaim probe treats a full
# page as incomplete evidence and then removes nothing, so this must stay far
# above any real registry: xspeed-dev passed the old 10,000 on 2026-11-19 and
# its nightly cleanup refused every run after that.
RESOURCE_INDEX_LIMIT = 200_000


def read_resource_index(path: str | Path) -> dict[str, list[dict[str, Any]]]:
    """Read bounded job/workspace/artifact retention evidence without writes."""
    database = Path(path).expanduser().resolve()
    if not database.is_file():
        return {"jobs": [], "artifacts": []}
    connection = sqlite3.connect(
        f"{database.as_uri()}?mode=ro",
        uri=True,
        timeout=1,
    )
    connection.row_factory = sqlite3.Row
    try:
        job_columns = {
            row[1] for row in connection.execute("PRAGMA table_info(jobs)")
        }
        workspace_id_column = (
            "workspace_id" if "workspace_id" in job_columns
            else "NULL AS workspace_id"
        )
        jobs = [
            dict(row) for row in connection.execute(
                "SELECT job_id, project_root, project_identity, target_kind, "
                f"remote_name, lifecycle, {workspace_id_column}, workspace_label, workspace_mode, "
                "cleanup_policy, cleanup_state, finished_at "
                "FROM jobs ORDER BY job_id LIMIT ?", (RESOURCE_INDEX_LIMIT,)
            )
        ]
        artifacts = [
            dict(row) for row in connection.execute(
                "SELECT a.artifact_id, a.job_id, a.stored_relative_path, "
                "a.display_name, a.size_bytes, a.expires_at, a.status, "
                "j.lifecycle AS job_lifecycle "
                "FROM artifacts a JOIN jobs j ON j.job_id=a.job_id "
                "ORDER BY a.artifact_id LIMIT ?", (RESOURCE_INDEX_LIMIT,)
            )
        ]
        return {"jobs": jobs, "artifacts": artifacts}
    finally:
        connection.close()


def _bounded_text(value: object, label: str, *, maximum: int = MAX_SUBMISSION_TEXT,
                  allow_none: bool = False) -> str | None:
    if value is None and allow_none:
        return None
    if not isinstance(value, str) or len(value.encode("utf-8")) > maximum or any(
            ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError(f"{label} is invalid or exceeds the durable snapshot limit")
    return value


def _bounded_strings(values: object, label: str, *, maximum: int = MAX_SUBMISSION_ITEMS) -> list[str]:
    if isinstance(values, (str, bytes)) or not isinstance(values, (list, tuple)) or len(values) > maximum:
        raise ValueError(f"{label} exceeds the durable snapshot limit")
    return [_bounded_text(value, label) for value in values]


def _bounded_argv(values: object) -> list[str]:
    if isinstance(values, (str, bytes)) or not isinstance(values, (list, tuple)) or len(values) > MAX_SUBMISSION_ITEMS:
        raise JobSubmissionTooLarge(
            f"command arguments exceed the durable snapshot limit ({MAX_SUBMISSION_ITEMS} arguments)")
    result = []
    for value in values:
        if not isinstance(value, str) or not value or "\x00" in value:
            raise ValueError("command argument is invalid: it is empty or holds a NUL byte")
        if len(value.encode("utf-8")) > MAX_SUBMISSION_SNAPSHOT_BYTES:
            raise JobSubmissionTooLarge(
                f"command argument exceeds the durable snapshot limit ({MAX_SUBMISSION_SNAPSHOT_BYTES} bytes)")
        result.append(value)
    return result


def _safe_difference(item: object) -> dict[str, Any]:
    if not isinstance(item, dict) or not item.get("id"):
        raise ValueError("compatibility difference is invalid")
    return {
        "id": _bounded_text(item["id"], "compatibility difference id", maximum=128),
        "workflow": _bounded_text(item.get("workflow", ""), "compatibility workflow", maximum=1_024),
        "location": _bounded_text(item.get("location", ""), "compatibility location", maximum=1_024),
        "severity": _bounded_text(item.get("severity", "notice"), "compatibility severity", maximum=64),
        "accepted": bool(item.get("accepted")),
        "detail": _bounded_text(item.get("detail", item.get("message", "")),
                                "compatibility detail", maximum=MAX_DIFFERENCE_DETAIL),
        "catalog_version": _bounded_text(item.get("catalog_version", "unknown"),
                                         "compatibility catalog version", maximum=128),
    }


def _canonical_submission_snapshot(submission: JobSubmission) -> str:
    raw = submission.as_dict()
    differences = raw.get("compatibility_differences", ())
    if len(differences) > MAX_SUBMISSION_ITEMS:
        raise ValueError("compatibility differences exceed the durable snapshot limit")
    source = raw["source"]
    from .server_cli_retained import retained_provenance_value
    raw_provenance = dict(raw.get("execution_policy_provenance") or {})
    provenance = {}
    for key, value in raw_provenance.items():
        key = _bounded_text(key, "execution policy provenance key", maximum=64)
        retained = retained_provenance_value(key, value, submission=raw, provenance=raw_provenance)
        provenance[key] = (retained if retained is not None else
                           _bounded_text(value, "execution policy provenance value", maximum=128))
    snapshot = {
        "version": 1,
        "kind": _bounded_text(raw["kind"], "job kind", maximum=64),
        "project_root": _bounded_text(raw["project_root"], "project root"),
        "project_identity": _bounded_text(raw["project_identity"], "project identity"),
        "target_kind": raw["target_kind"],
        "remote_name": _bounded_text(raw.get("remote_name"), "remote name", maximum=64, allow_none=True),
        "workspace_label": _bounded_text(raw["workspace_label"], "workspace label", maximum=64),
        "workspace_mode": raw["workspace_mode"],
        "materialization_source_root": _bounded_text(
            raw.get("materialization_source_root"),
            "materialization source root", allow_none=True),
        "argv": _bounded_argv(raw["argv"]),
        "cwd_relative": _bounded_text(raw["cwd_relative"], "working directory"),
        "execution_profile": _bounded_text(raw["execution_profile"], "execution profile", maximum=64),
        "output_profile": _bounded_text(raw["output_profile"], "output profile", maximum=64),
        "output_profile_definition": raw.get("output_profile_definition", {}),
        "deadline_seconds": int(raw["deadline_seconds"]),
        "deadline_source": _bounded_text(raw["deadline_source"], "deadline source", maximum=128),
        "deadline_reminder": _bounded_text(raw.get("deadline_reminder"), "deadline reminder",
                                             maximum=1_024, allow_none=True),
        "stall_seconds": int(raw["stall_seconds"]),
        "cancel_grace_seconds": int(raw["cancel_grace_seconds"]),
        "cancel_on_stall": bool(raw["cancel_on_stall"]),
        "cleanup_policy": raw["cleanup_policy"],
        "execution_policy_provenance": provenance,
        "request_id": _bounded_text(raw.get("request_id"), "request id", maximum=64, allow_none=True),
        "parent_job_id": raw.get("parent_job_id"),
        "retry_of_job_id": raw.get("retry_of_job_id"),
        "attempt": int(raw["attempt"]),
        # Environment values never enter this snapshot; only validated key names do.
        "environment_keys": _bounded_strings(raw.get("environment_keys", ()), "environment key"),
        "artifact_paths": _bounded_strings(raw.get("artifact_paths", ()), "artifact path"),
        "depends_on": _bounded_strings(raw.get("depends_on", ()), "job dependency"),
        "failure_policy": raw["failure_policy"],
        "compatibility_differences": [_safe_difference(item) for item in differences],
        "sync_relationship_id": _bounded_text(
            raw.get("sync_relationship_id"), "synchronization relationship id",
            maximum=160, allow_none=True,
        ),
        "sync_generation_id": _bounded_text(
            raw.get("sync_generation_id"), "synchronization generation id",
            maximum=160, allow_none=True,
        ),
        "source_access": _bounded_text(
            raw.get("source_access"), "source access", maximum=32, allow_none=True,
        ),
        "parallel_safe": bool(raw.get("parallel_safe", False)),
        "source": {
            "identity": _bounded_text(source["identity"], "source identity"),
            "commit": _bounded_text(source.get("commit"), "source commit", allow_none=True),
            "dirty_digest": _bounded_text(source.get("dirty_digest"), "source dirty digest", allow_none=True),
        },
    }
    if source.get('content_digest') is not None:
        snapshot['source']['content_digest'] = _bounded_text(
            source['content_digest'], 'source content digest', maximum=71)
    payload = json.dumps(snapshot, sort_keys=True, separators=(",", ":"))
    if len(payload.encode("utf-8")) > MAX_SUBMISSION_SNAPSHOT_BYTES:
        raise JobSubmissionTooLarge("canonical submission snapshot exceeds 65536 bytes")
    return payload


def read_checkout_admissions(database, checkout, *, request_id=None, project_identity=None):
    """Read live bindings and the exact replay candidate without mutating state."""
    database = Path(database)
    if not database.exists():
        return []
    connection = sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True)
    connection.row_factory = sqlite3.Row
    try:
        return [dict(row) for row in connection.execute(
            "SELECT job_id,request_id,project_identity,source_identity,submission_json FROM jobs "
            "WHERE project_root=? AND (lifecycle IN ('accepted','queued','running','cancelling') "
            "OR EXISTS (SELECT 1 FROM workspace_leases l WHERE l.job_id=jobs.job_id) "
            "OR (request_id=? AND project_identity=?)) LIMIT 129",
            (str(Path(checkout).resolve(strict=False)), request_id, project_identity))]
    finally:
        connection.close()


class JobRepository:
    @classmethod
    def open_existing(cls, path: str | Path, *, read_only: bool = True,
                      busy_timeout_ms: int = 5_000):
        """Open the current schema without creation, migration or reconciliation."""
        selected = Path(path).expanduser().absolute()
        info = selected.lstat()
        if (selected.resolve() != selected or not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.geteuid() or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) & 0o022):
            raise JobRepositoryError("existing job registry ownership is unavailable")
        result = cls.__new__(cls)
        result.path = selected
        mode = "ro" if read_only else "rw"
        result.connection = sqlite3.connect(selected.as_uri() + "?mode=" + mode,
            uri=True, timeout=busy_timeout_ms / 1000, isolation_level=None,
            check_same_thread=False)
        result.connection.row_factory = sqlite3.Row
        result._lock = threading.RLock()
        result._checkpoint_on_close = False
        try:
            if result.schema_version() != SCHEMA_VERSION:
                raise JobRepositoryError("existing job registry schema is unavailable")
            result.connection.execute("PRAGMA foreign_keys=ON")
            if not read_only:
                result.connection.execute("PRAGMA synchronous=FULL")
            return result
        except BaseException:
            result.connection.close()
            raise

    @contextmanager
    def rendered_source_custody(self, roots, original_job_id):
        """Hold admission/lease writers while proving released source consumers.

        No startup reconciliation, lease release or job/result mutation. This
        narrowly serves rendered-source repair, not execution or recovery.
        """
        validate_job_id(original_job_id)
        roots = tuple(Path(root).absolute() for root in roots)
        with self.transaction(immediate=True) as conn:
            rows = conn.execute('SELECT job_id,project_root,lifecycle,finished_at, '
                                'CASE WHEN length(result_json)<=65536 THEN result_json ELSE NULL END AS result_json '
                                'FROM jobs ORDER BY job_id LIMIT 4097').fetchall()
            for table in ('workspace_leases', 'host_capacity_leases'):
                if conn.execute('SELECT 1 FROM ' + table + ' l LEFT JOIN jobs j ON j.job_id=l.job_id '
                                'WHERE j.job_id IS NULL LIMIT 1').fetchone():
                    raise JobRepositoryError('source lease ownership is unavailable')
            if len(rows) > 4096:
                raise JobRepositoryError('source custody inventory exceeds bounds')
            relevant = []
            matched_roots = set()
            for row in rows:
                if (not isinstance(row['project_root'], str) or len(row['project_root'].encode()) > 4096
                        or not Path(row['project_root']).is_absolute()):
                    raise JobRepositoryError('source consumer root is unavailable')
                path = Path(row['project_root'])
                matches = [i for i, root in enumerate(roots)
                           if path == root or root in path.parents or path in root.parents]
                if not matches:
                    continue
                matched_roots.update(matches)
                if (row['lifecycle'] not in ('succeeded', 'failed', 'timed_out', 'cancelled', 'interrupted')
                        or not row['finished_at'] or not isinstance(row['result_json'], str)
                        or len(row['result_json'].encode()) > 65536):
                    raise JobRepositoryError('source consumer is active or uncertain')
                stopped = json.loads(row['result_json'])
                if (stopped.get('owned_work_stopped') is not True or stopped.get('stop_error') is not None
                        or not isinstance(stopped.get('owned_descendants'), list)
                        or len(stopped['owned_descendants']) > 1024):
                    raise JobRepositoryError('source consumer cessation is unproved')
                if (conn.execute('SELECT 1 FROM workspace_leases WHERE job_id=? LIMIT 1', (row['job_id'],)).fetchone()
                        or conn.execute('SELECT 1 FROM host_capacity_leases WHERE job_id=? LIMIT 1', (row['job_id'],)).fetchone()):
                    raise JobRepositoryError('source consumer retains custody')
                process = conn.execute('SELECT host_boot_id,supervisor_pid,child_pid,child_pgid '
                                       'FROM process_identities WHERE job_id=?', (row['job_id'],)).fetchone()
                if process is None:
                    raise JobRepositoryError('source consumer identity is unavailable')
                relevant.append({'job_id': row['job_id'], 'process': dict(process),
                                 'descendants': stopped['owned_descendants']})
            if (len(matched_roots) != len(roots)
                    or original_job_id not in {row['job_id'] for row in relevant}):
                raise JobRepositoryError('original source custody binding is unavailable')
            yield relevant

    def __init__(self, path: str | Path, *, busy_timeout_ms: int = 5_000) -> None:
        self.path = Path(path).expanduser().resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.connection = sqlite3.connect(
            self.path, timeout=busy_timeout_ms / 1000, isolation_level=None,
            check_same_thread=False,
        )
        self.connection.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with _INITIALIZATION_LOCK:
            self.connection.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)}")
            self.connection.execute("PRAGMA foreign_keys=ON")
            self.connection.execute("PRAGMA synchronous=FULL")
            current_mode = self.connection.execute("PRAGMA journal_mode").fetchone()[0]
            if current_mode.lower() != "wal":
                self.connection.execute("PRAGMA journal_mode=WAL")
            self._migrate()

    def close(self) -> None:
        try:
            if getattr(self, "_checkpoint_on_close", True):
                self.connection.execute("PRAGMA wal_checkpoint(PASSIVE)")
        except sqlite3.Error:
            pass
        self.connection.close()

    @contextmanager
    def transaction(self, *, immediate: bool = False) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self.connection.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
            try:
                yield self.connection
                self.connection.commit()
            except BaseException:
                self.connection.rollback()
                raise

    def _migrate(self) -> None:
        schema = """
        CREATE TABLE IF NOT EXISTS schema_meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS jobs (
            job_id TEXT PRIMARY KEY,
            request_id TEXT,
            request_digest TEXT NOT NULL,
            parent_job_id TEXT REFERENCES jobs(job_id),
            root_job_id TEXT REFERENCES jobs(job_id),
            retry_of_job_id TEXT REFERENCES jobs(job_id),
            attempt INTEGER NOT NULL CHECK(attempt >= 1),
            kind TEXT NOT NULL,
            project_root TEXT NOT NULL,
            project_identity TEXT NOT NULL,
            target_kind TEXT NOT NULL,
            remote_name TEXT,
            workspace_id TEXT,
            workspace_authority_digest TEXT,
            workspace_label TEXT NOT NULL,
            workspace_mode TEXT NOT NULL,
            lifecycle TEXT NOT NULL,
            health TEXT NOT NULL,
            depends_on_json TEXT NOT NULL DEFAULT '[]',
            failure_policy TEXT NOT NULL DEFAULT 'fail-fast',
            queue_reason TEXT,
            queue_position INTEGER,
            launch_owner_boot_id TEXT,
            launch_owner_pid INTEGER,
            launch_owner_start_identity TEXT,
            command_json TEXT NOT NULL,
            cwd_relative TEXT NOT NULL,
            environment_keys_json TEXT NOT NULL,
            execution_profile TEXT NOT NULL,
            output_profile TEXT NOT NULL,
            deadline_seconds INTEGER NOT NULL CHECK(deadline_seconds > 0),
            deadline_source TEXT NOT NULL,
            deadline_reminder TEXT,
            stall_seconds INTEGER NOT NULL CHECK(stall_seconds > 0),
            cancel_grace_seconds INTEGER NOT NULL DEFAULT 20 CHECK(cancel_grace_seconds > 0),
            cancel_on_stall INTEGER NOT NULL,
            cleanup_policy TEXT NOT NULL,
            execution_policy_provenance_json TEXT NOT NULL DEFAULT '{}',
            source_identity TEXT NOT NULL,
            source_commit TEXT,
            source_dirty_digest TEXT,
            sync_relationship_id TEXT,
            sync_generation_id TEXT,
            source_access TEXT,
            parallel_safe INTEGER NOT NULL DEFAULT 0,
            accepted_at TEXT NOT NULL,
            queued_at TEXT,
            started_at TEXT,
            finished_at TEXT,
            updated_at TEXT NOT NULL,
            exit_code INTEGER,
            termination_reason TEXT,
            output_completeness TEXT NOT NULL DEFAULT 'active',
            cleanup_state TEXT NOT NULL DEFAULT 'not_requested',
            integrity_sha256 TEXT,
            result_json TEXT,
            submission_json TEXT
        );
        CREATE UNIQUE INDEX IF NOT EXISTS jobs_request_identity
            ON jobs(target_kind, IFNULL(remote_name, ''), project_identity, request_id)
            WHERE request_id IS NOT NULL;
        CREATE INDEX IF NOT EXISTS jobs_project_time ON jobs(project_identity, accepted_at);
        CREATE INDEX IF NOT EXISTS jobs_workspace_lifecycle ON jobs(workspace_label, lifecycle);
        CREATE INDEX IF NOT EXISTS jobs_parent_attempt ON jobs(parent_job_id, attempt);
        -- Read by every command that opens the job services: the newest jobs, the
        -- active or queued ones, and whether a kind ever ran.
        CREATE INDEX IF NOT EXISTS jobs_accepted ON jobs(accepted_at, job_id);
        CREATE INDEX IF NOT EXISTS jobs_lifecycle ON jobs(lifecycle, accepted_at, job_id);
        CREATE INDEX IF NOT EXISTS jobs_kind ON jobs(kind);
        CREATE TABLE IF NOT EXISTS process_identities (
            job_id TEXT PRIMARY KEY REFERENCES jobs(job_id) ON DELETE CASCADE,
            host_boot_id TEXT NOT NULL,
            supervisor_pid INTEGER NOT NULL,
            supervisor_start_identity TEXT NOT NULL,
            supervisor_nonce_hash TEXT NOT NULL,
            child_pid INTEGER,
            child_pgid INTEGER,
            child_cgroup_path TEXT,
            child_start_identity TEXT,
            recorded_at TEXT NOT NULL,
            last_verified_at TEXT
        );
        CREATE TABLE IF NOT EXISTS heartbeats (
            job_id TEXT PRIMARY KEY REFERENCES jobs(job_id) ON DELETE CASCADE,
            supervisor_at TEXT NOT NULL,
            child_observed_at TEXT,
            last_output_at TEXT,
            last_activity_at TEXT,
            last_progress_at TEXT,
            last_metric_at TEXT,
            metric_digest TEXT,
            health_evidence_json TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS workspace_leases (
            lease_id TEXT PRIMARY KEY,
            target_namespace TEXT NOT NULL,
            project_identity TEXT NOT NULL,
            workspace_label TEXT NOT NULL,
            job_id TEXT NOT NULL REFERENCES jobs(job_id) ON DELETE CASCADE,
            mode TEXT NOT NULL,
            parallel_safe INTEGER NOT NULL,
            sync_generation_id TEXT,
            source_access TEXT,
            acquired_at TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            heartbeat_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS host_capacity_leases (
            slot INTEGER PRIMARY KEY,
            job_id TEXT UNIQUE NOT NULL REFERENCES jobs(job_id) ON DELETE CASCADE,
            acquired_at TEXT NOT NULL,
            heartbeat_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS output_streams (
            job_id TEXT NOT NULL REFERENCES jobs(job_id) ON DELETE CASCADE,
            stream TEXT NOT NULL,
            first_sequence INTEGER NOT NULL DEFAULT 0,
            next_sequence INTEGER NOT NULL DEFAULT 0,
            bytes_stored INTEGER NOT NULL DEFAULT 0,
            events_stored INTEGER NOT NULL DEFAULT 0,
            segments INTEGER NOT NULL DEFAULT 0,
            last_segment_bytes INTEGER NOT NULL DEFAULT 0,
            complete INTEGER NOT NULL DEFAULT 0,
            sha256 TEXT,
            available INTEGER NOT NULL DEFAULT 1,
            updated_at TEXT NOT NULL,
            PRIMARY KEY(job_id, stream)
        );
        CREATE TABLE IF NOT EXISTS job_events (
            job_id TEXT NOT NULL REFERENCES jobs(job_id) ON DELETE CASCADE,
            sequence INTEGER NOT NULL,
            kind TEXT NOT NULL,
            occurred_at TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            PRIMARY KEY(job_id, sequence)
        );
        CREATE TABLE IF NOT EXISTS metrics_index (
            job_id TEXT PRIMARY KEY REFERENCES jobs(job_id) ON DELETE CASCADE,
            samples INTEGER NOT NULL DEFAULT 0,
            first_at TEXT,
            last_at TEXT,
            sha256 TEXT,
            complete INTEGER NOT NULL DEFAULT 0,
            available INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE IF NOT EXISTS artifacts (
            artifact_id TEXT PRIMARY KEY,
            job_id TEXT NOT NULL REFERENCES jobs(job_id) ON DELETE CASCADE,
            declared_path TEXT,
            stored_relative_path TEXT NOT NULL,
            display_name TEXT NOT NULL,
            kind TEXT NOT NULL DEFAULT 'file',
            size_bytes INTEGER NOT NULL,
            sha256 TEXT NOT NULL,
            media_type TEXT NOT NULL DEFAULT 'application/octet-stream',
            created_at TEXT NOT NULL,
            expires_at TEXT,
            status TEXT NOT NULL DEFAULT 'available',
            reason TEXT
        );
        CREATE TABLE IF NOT EXISTS compatibility_differences (
            job_id TEXT NOT NULL REFERENCES jobs(job_id) ON DELETE CASCADE,
            difference_id TEXT NOT NULL,
            workflow_path TEXT NOT NULL,
            location TEXT NOT NULL,
            severity TEXT NOT NULL,
            accepted INTEGER NOT NULL,
            detail TEXT NOT NULL,
            catalog_version TEXT NOT NULL,
            PRIMARY KEY(job_id, difference_id, location)
        );
        """
        with self._lock:
            self.connection.executescript(schema)
        # Additive upgrades and version publication share one full-durability
        # transaction. A crash cannot advertise the new version before every
        # required column exists; old rows remain nullable/backward readable.
        with self.transaction(immediate=True) as connection:
            columns = {row[1] for row in connection.execute("PRAGMA table_info(jobs)")}
            for name, declaration in (
                ("depends_on_json", "TEXT NOT NULL DEFAULT '[]'"),
                ("failure_policy", "TEXT NOT NULL DEFAULT 'fail-fast'"),
                ("deadline_reminder", "TEXT"),
                ("cancel_grace_seconds", "INTEGER NOT NULL DEFAULT 20"),
                ("execution_policy_provenance_json", "TEXT NOT NULL DEFAULT '{}'") ,
                ("queue_reason", "TEXT"),
                ("queue_position", "INTEGER"),
                ("submission_json", "TEXT"),
                ("sync_relationship_id", "TEXT"),
                ("sync_generation_id", "TEXT"),
                ("source_access", "TEXT"),
                ("parallel_safe", "INTEGER NOT NULL DEFAULT 0"),
                ("workspace_id", "TEXT"),
                ("workspace_authority_digest", "TEXT"),
                ("launch_owner_boot_id", "TEXT"),
                ("launch_owner_pid", "INTEGER"),
                ("launch_owner_start_identity", "TEXT"),
            ):
                if name not in columns:
                    connection.execute(f"ALTER TABLE jobs ADD COLUMN {name} {declaration}")
            output_columns = {row[1] for row in connection.execute("PRAGMA table_info(output_streams)")}
            if "available" not in output_columns:
                connection.execute("ALTER TABLE output_streams ADD COLUMN available INTEGER NOT NULL DEFAULT 1")
            metric_columns = {row[1] for row in connection.execute("PRAGMA table_info(metrics_index)")}
            if "available" not in metric_columns:
                connection.execute("ALTER TABLE metrics_index ADD COLUMN available INTEGER NOT NULL DEFAULT 1")
            lease_columns = {row[1] for row in connection.execute("PRAGMA table_info(workspace_leases)")}
            for name, declaration in (
                ("sync_generation_id", "TEXT"),
                ("source_access", "TEXT"),
            ):
                if name not in lease_columns:
                    connection.execute(
                        f"ALTER TABLE workspace_leases ADD COLUMN {name} {declaration}"
                    )
            process_columns = {
                row[1] for row in connection.execute(
                    "PRAGMA table_info(process_identities)")
            }
            if "child_cgroup_path" not in process_columns:
                connection.execute(
                    "ALTER TABLE process_identities ADD COLUMN child_cgroup_path TEXT")
            connection.execute(
                "INSERT INTO schema_meta(key, value) VALUES('schema_version', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(SCHEMA_VERSION),),
            )
            # Independent additive extension: existing job schema/projections stay
            # at version 7. Publish the extension version in this same transaction.
            from .credential_operations import initialize_schema
            initialize_schema(connection)

    def credential_operations(self) -> CredentialOperationRepository:
        """Return the jobs-owned nonsecret ledger; this is not admission authority.

        Repository initialization installs the extension. Lookup on the returned
        owner only reads retained rows and never initializes installation identity.
        """
        from .credential_operations import CredentialOperationRepository
        return CredentialOperationRepository(self)

    def schema_version(self) -> int:
        row = self.connection.execute(
            "SELECT value FROM schema_meta WHERE key='schema_version'"
        ).fetchone()
        return int(row[0])

    def get_retention_bookmark(self, *, storage_pressure: bool = False) -> str | None:
        key = "retention_bookmark_pressure" if storage_pressure else "retention_bookmark_normal"
        row = self.connection.execute("SELECT value FROM schema_meta WHERE key=?", (key,)).fetchone()
        return str(row[0]) if row is not None else None

    def set_retention_bookmark(self, cursor_job_id: str | None, *, storage_pressure: bool = False) -> None:
        key = "retention_bookmark_pressure" if storage_pressure else "retention_bookmark_normal"
        with self.transaction(immediate=True) as connection:
            if cursor_job_id is None:
                connection.execute("DELETE FROM schema_meta WHERE key=?", (key,))
            else:
                connection.execute(
                    "INSERT INTO schema_meta(key,value) VALUES(?,?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, cursor_job_id))

    @staticmethod
    def _row(row: sqlite3.Row | None) -> dict[str, Any] | None:
        return dict(row) if row is not None else None

    def replay(self, submission: JobSubmission) -> dict[str, Any] | None:
        """Return one exact durable request replay without creating side effects."""
        if submission.request_id is None:
            return None
        row = self.connection.execute(
            "SELECT * FROM jobs WHERE target_kind=? AND IFNULL(remote_name, '')=? "
            "AND project_identity=? AND request_id=?",
            (submission.target_kind, submission.remote_name or "",
             submission.project_identity, submission.request_id),
        ).fetchone()
        if row is None:
            return None
        if row["request_digest"] != submission.canonical_digest():
            raise RequestIdConflict(
                "request id was already used for a different submission")
        return dict(row)

    def accept(self, submission: JobSubmission, *,
               workspace_id: str | None = None,
               workspace_authority_digest: str | None = None,
               request_digest: str | None = None,
               ) -> tuple[dict[str, Any], bool]:
        # Persisted argv is later executed verbatim. Refuse credential-bearing
        # forms instead of redacting them into a different command.
        require_safe_argv(submission.argv)
        if (workspace_id is not None and
                (not isinstance(workspace_id, str) or
                 not re.fullmatch(r"ws_[0-9a-f]{32}", workspace_id))):
            raise ValueError("workspace id is invalid")
        if (workspace_authority_digest is not None and
                (not isinstance(workspace_authority_digest, str) or
                 not re.fullmatch(r"sha256:[0-9a-f]{64}", workspace_authority_digest))):
            raise ValueError("workspace authority digest is invalid")
        digest = request_digest or submission.canonical_digest()
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError("request digest is invalid")
        now = _now()
        with self.transaction(immediate=True) as connection:
            if submission.request_id is not None:
                existing = connection.execute(
                    "SELECT * FROM jobs WHERE target_kind=? AND IFNULL(remote_name, '')=? "
                    "AND project_identity=? AND request_id=?",
                    (submission.target_kind, submission.remote_name or "",
                     submission.project_identity, submission.request_id),
                ).fetchone()
                if existing is not None:
                    if existing["request_digest"] != digest:
                        raise RequestIdConflict("request id was already used for a different submission")
                    if (workspace_id is not None and
                            existing["workspace_id"] != workspace_id):
                        raise JobRepositoryError(
                            "request workspace identity changed")
                    if existing["workspace_authority_digest"] != workspace_authority_digest:
                        raise JobRepositoryError(
                            "request workspace authority changed")
                    return dict(existing), True
            # Returning an existing receipt is not new admission. Fence only
            # new rows, atomically with the insertion and cancellation intent.
            if submission.parent_job_id:
                parent = connection.execute(
                    "SELECT kind, termination_reason FROM jobs WHERE job_id=?",
                    (submission.parent_job_id,),
                ).fetchone()
                if (parent and parent["kind"] == "matrix" and not submission.retry_of_job_id
                        and parent["termination_reason"] in {"matrix_reconciled", "matrix_expired"}):
                    raise JobTransitionConflict("matrix acceptance has expired")
                from .server_cli_lineage import check_server_cli_lineage, MAX_ANCESTORS, ServerCliLineageError
                ancestors = self._server_cli_ancestry(connection, submission.parent_job_id)
                check_server_cli_lineage(ancestors)
                if len(ancestors) >= MAX_ANCESTORS:
                    raise ServerCliLineageError('parent_context_unavailable')
            submission_json = _canonical_submission_snapshot(submission)
            job_id = new_job_id()
            values = (
                job_id, submission.request_id, digest, submission.parent_job_id, None,
                submission.retry_of_job_id, submission.attempt, submission.kind,
                submission.project_root, submission.project_identity, submission.target_kind,
                submission.remote_name, workspace_id, workspace_authority_digest,
                submission.workspace_label, submission.workspace_mode,
                Lifecycle.ACCEPTED.value, Health.UNKNOWN.value,
                json.dumps(list(submission.depends_on)), submission.failure_policy, None, None,
                json.dumps(list(submission.argv)),
                submission.cwd_relative, json.dumps(list(submission.environment_keys)),
                submission.execution_profile, submission.output_profile,
                submission.deadline_seconds, submission.deadline_source,
                submission.deadline_reminder, submission.stall_seconds, submission.cancel_grace_seconds,
                int(submission.cancel_on_stall), submission.cleanup_policy,
                json.dumps(dict(submission.execution_policy_provenance or {}), sort_keys=True),
                submission.source.identity, submission.source.commit,
                submission.source.dirty_digest,
                submission.sync_relationship_id, submission.sync_generation_id,
                submission.source_access, int(submission.parallel_safe),
                now, now, submission_json,
            )
            connection.execute(
                """INSERT INTO jobs(
                    job_id, request_id, request_digest, parent_job_id, root_job_id,
                    retry_of_job_id, attempt, kind, project_root, project_identity,
                    target_kind, remote_name, workspace_id, workspace_authority_digest,
                    workspace_label, workspace_mode, lifecycle,
                    health, depends_on_json, failure_policy, queue_reason, queue_position,
                    command_json, cwd_relative, environment_keys_json,
                    execution_profile, output_profile, deadline_seconds, deadline_source,
                    deadline_reminder, stall_seconds, cancel_grace_seconds, cancel_on_stall, cleanup_policy,
                    execution_policy_provenance_json, source_identity,
                    source_commit, source_dirty_digest, sync_relationship_id,
                    sync_generation_id, source_access, parallel_safe,
                    accepted_at, updated_at, submission_json
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                values,
            )
            root = submission.parent_job_id or job_id
            connection.execute("UPDATE jobs SET root_job_id=? WHERE job_id=?", (root, job_id))
            row = connection.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
            return dict(row), False

    def get(self, job_id: str) -> dict[str, Any]:
        row = self.connection.execute("SELECT * FROM jobs WHERE job_id=?", (validate_job_id(job_id),)).fetchone()
        if row is None:
            raise _job_not_found(job_id)
        return dict(row)

    @staticmethod
    def _server_cli_ancestry(connection, job_id):
        from .server_cli_lineage import CANCEL_EVENT, MAX_ANCESTORS, ServerCliLineageError
        rows, seen = [], set()
        while job_id is not None:
            if job_id in seen or len(rows) >= MAX_ANCESTORS:
                raise ServerCliLineageError('parent_context_unavailable')
            seen.add(job_id)
            row = connection.execute('SELECT * FROM jobs WHERE job_id=?', (validate_job_id(job_id),)).fetchone()
            if row is None:
                raise ServerCliLineageError('parent_context_unavailable')
            value = dict(row)
            value['server_cli_cancel_requested'] = connection.execute(
                'SELECT 1 FROM job_events WHERE job_id=? AND kind=? LIMIT 1', (job_id, CANCEL_EVENT)).fetchone() is not None
            rows.append(value)
            job_id = value['parent_job_id']
        return rows

    def server_cli_ancestry(self, job_id):
        """Read the complete actual chain and cancellation ledger consistently."""
        with self._lock:
            if self.connection.in_transaction:
                return self._server_cli_ancestry(self.connection, job_id)
            with self.transaction() as connection:
                return self._server_cli_ancestry(connection, job_id)

    def request_server_cli_cancellation(self, job_id):
        """Durable admission fence, committed before traversing descendants."""
        from .server_cli_lineage import CANCEL_EVENT
        with self.transaction(immediate=True) as connection:
            row = connection.execute('SELECT kind FROM jobs WHERE job_id=?', (validate_job_id(job_id),)).fetchone()
            if row is None or row['kind'] != 'server-cli':
                raise JobRepositoryError('server_cli_cancellation_identity_unavailable')
            if connection.execute('SELECT 1 FROM job_events WHERE job_id=? AND kind=? LIMIT 1', (job_id, CANCEL_EVENT)).fetchone():
                return
            sequence = connection.execute('SELECT COALESCE(MAX(sequence), -1)+1 FROM job_events WHERE job_id=?', (job_id,)).fetchone()[0]
            connection.execute('INSERT INTO job_events(job_id,sequence,kind,occurred_at,payload_json) VALUES(?,?,?,?,?)',
                (job_id, sequence, CANCEL_EVENT, _now(), '{}'))

    def bind_sync_projection(self, job_id: str, submission: JobSubmission, *,
                             workspace_id: str | None = None,
                             workspace_authority_digest: str | None = None) -> dict[str, Any]:
        """Bind a queued synchronized job to its now-accepted source projection."""
        validate_job_id(job_id)
        if submission.sync_relationship_id is None:
            raise JobRepositoryError("synchronized projection identity is missing")
        snapshot = _canonical_submission_snapshot(submission)
        with self.transaction(immediate=True) as connection:
            row = connection.execute(
                "SELECT * FROM jobs WHERE job_id=?", (job_id,),
            ).fetchone()
            if row is None:
                raise _job_not_found(job_id)
            if row["lifecycle"] != Lifecycle.QUEUED.value:
                raise JobRepositoryError("only a queued job can bind a synchronization projection")
            if (
                row["sync_relationship_id"] != submission.sync_relationship_id
                or row["sync_generation_id"] != submission.sync_generation_id
                or row["project_identity"] != submission.project_identity
            ):
                raise JobRepositoryError("synchronization projection identity changed")
            connection.execute(
                "UPDATE jobs SET project_root=?, workspace_mode=?, source_identity=?, "
                "source_commit=?, source_dirty_digest=?, workspace_id=?, "
                "workspace_authority_digest=?, submission_json=?, updated_at=? WHERE job_id=?",
                (
                    submission.project_root, submission.workspace_mode,
                    submission.source.identity, submission.source.commit,
                    submission.source.dirty_digest, workspace_id,
                    workspace_authority_digest, snapshot, _now(), job_id,
                ),
            )
            rebound = connection.execute(
                "SELECT * FROM jobs WHERE job_id=?", (job_id,),
            ).fetchone()
            return dict(rebound)

    def retarget_pending_sync(self, job_id: str, submission: JobSubmission) -> dict[str, Any]:
        """Move an unlaunched pending job to the relationship's newer generation."""
        validate_job_id(job_id)
        snapshot = _canonical_submission_snapshot(submission)
        with self.transaction(immediate=True) as connection:
            row = connection.execute(
                "SELECT * FROM jobs WHERE job_id=?", (job_id,),
            ).fetchone()
            if row is None:
                raise _job_not_found(job_id)
            if (
                row["lifecycle"] != Lifecycle.QUEUED.value
                or row["queue_reason"] != "sync_generation_pending"
                or row["sync_relationship_id"] != submission.sync_relationship_id
                or row["project_identity"] != submission.project_identity
            ):
                raise JobRepositoryError("pending synchronization identity changed")
            connection.execute(
                "UPDATE jobs SET sync_generation_id=?, submission_json=?, updated_at=? "
                "WHERE job_id=?",
                (submission.sync_generation_id, snapshot, _now(), job_id),
            )
            rebound = connection.execute(
                "SELECT * FROM jobs WHERE job_id=?", (job_id,),
            ).fetchone()
            return dict(rebound)

    def claim_pending_sync_launch(
        self, job_id: str, *, owner_boot_id: str, owner_pid: int,
        owner_start_identity: str,
    ) -> dict[str, Any] | None:
        """Atomically give one observer ownership of a queued sync launch."""
        validate_job_id(job_id)
        with self.transaction(immediate=True) as connection:
            changed = connection.execute(
                "UPDATE jobs SET queue_reason='sync_generation_launching', "
                "launch_owner_boot_id=?, launch_owner_pid=?, "
                "launch_owner_start_identity=?, updated_at=? "
                "WHERE job_id=? AND lifecycle='queued' "
                "AND queue_reason='sync_generation_pending'",
                (owner_boot_id, owner_pid, owner_start_identity, _now(), job_id),
            ).rowcount
            if changed != 1:
                return None
            row = connection.execute(
                "SELECT * FROM jobs WHERE job_id=?", (job_id,),
            ).fetchone()
            return dict(row)

    def commit_pending_sync_launch(
        self, job_id: str, *, owner_boot_id: str, owner_pid: int,
        owner_start_identity: str,
    ) -> dict[str, Any] | None:
        """Commit one live claim after admission and before supervisor launch."""
        validate_job_id(job_id)
        with self.transaction(immediate=True) as connection:
            changed = connection.execute(
                "UPDATE jobs SET queue_reason='sync_generation_launch_committed', "
                "updated_at=? WHERE job_id=? AND lifecycle='queued' "
                "AND queue_reason='sync_generation_launching' "
                "AND launch_owner_boot_id=? AND launch_owner_pid=? "
                "AND launch_owner_start_identity=?",
                (_now(), job_id, owner_boot_id, owner_pid,
                 owner_start_identity),
            ).rowcount
            if changed != 1:
                return None
            row = connection.execute(
                "SELECT * FROM jobs WHERE job_id=?", (job_id,),
            ).fetchone()
            return dict(row)

    def reset_pending_sync_launch(self, job_id: str) -> dict[str, Any]:
        """Return an unlaunched sync claim to its replayable pending queue."""
        validate_job_id(job_id)
        with self.transaction(immediate=True) as connection:
            changed = connection.execute(
                "UPDATE jobs SET queue_reason='sync_generation_pending', "
                "launch_owner_boot_id=NULL, launch_owner_pid=NULL, "
                "launch_owner_start_identity=NULL, updated_at=? "
                "WHERE job_id=? AND lifecycle='queued' "
                "AND queue_reason='sync_generation_launching'",
                (_now(), job_id),
            ).rowcount
            if changed != 1:
                raise JobRepositoryError("synchronization launch claim changed")
            row = connection.execute(
                "SELECT * FROM jobs WHERE job_id=?", (job_id,),
            ).fetchone()
            return dict(row)

    def submission_snapshot(self, job_id: str) -> dict[str, Any] | None:
        """Return bounded canonical input, or None for legacy/corrupt rows."""
        payload = self.get(job_id).get("submission_json")
        if not isinstance(payload, str) or not payload or len(payload.encode("utf-8")) > MAX_SUBMISSION_SNAPSHOT_BYTES:
            return None
        try:
            value = json.loads(payload)
        except (TypeError, ValueError):
            return None
        return value if isinstance(value, dict) and value.get("version") == 1 else None

    def list(self, *, limit: int = 50, project_identity: str | None = None,
             workspace_label: str | None = None, lifecycle: str | None = None,
             kind: str | None = None, active_only: bool = False,
             cursor_job_id: str | None = None) -> list[dict[str, Any]]:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
            raise ValueError("job list limit must be between 1 and 200")
        clauses = []
        values: list[Any] = []
        if project_identity is not None:
            clauses.append("project_identity=?")
            values.append(project_identity)
        if workspace_label is not None:
            clauses.append("workspace_label=?")
            values.append(workspace_label)
        if lifecycle is not None:
            clauses.append("lifecycle=?")
            values.append(lifecycle)
        if active_only:
            clauses.append("lifecycle IN ('accepted','queued','running','cancelling')")
        category = kind
        if category is not None:
            clauses.append("kind=?")
            values.append(category)
        if cursor_job_id is not None:
            validate_job_id(cursor_job_id)
            cursor = self.connection.execute(
                "SELECT accepted_at,job_id FROM jobs WHERE job_id=?",
                (cursor_job_id,),
            ).fetchone()
            if cursor is None:
                raise ValueError("job list cursor is stale")
            clauses.append("(accepted_at < ? OR (accepted_at = ? AND job_id < ?))")
            values.extend((cursor["accepted_at"], cursor["accepted_at"], cursor["job_id"]))
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = self.connection.execute(
            f"SELECT * FROM jobs{where} ORDER BY accepted_at DESC, job_id DESC LIMIT ?",
            (*values, limit),
        ).fetchall()
        return [dict(row) for row in rows]

    def list_expired_matrices(self, *, accepted_before: str, limit: int = 50) -> list[dict[str, Any]]:
        """Return active matrix parents accepted before a cutoff, oldest first.

        Parents that still own an active child are left out, so a busy host
        with many newer active rows, or old parents still waiting on their
        children, cannot keep a settleable expired matrix out of the page.
        """
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
            raise ValueError("expired matrix limit must be between 1 and 200")
        rows = self.connection.execute(
            "SELECT * FROM jobs p WHERE p.kind='matrix' "
            "AND p.lifecycle IN ('accepted','queued','running','cancelling') "
            "AND p.accepted_at <= ? AND NOT EXISTS ("
            "SELECT 1 FROM jobs c WHERE c.parent_job_id=p.job_id "
            "AND c.lifecycle IN ('accepted','queued','running','cancelling')) "
            "ORDER BY p.accepted_at ASC, p.job_id ASC LIMIT ?",
            (str(accepted_before), limit),
        ).fetchall()
        return [dict(row) for row in rows]

    def list_retention_candidates(
        self,
        *,
        limit: int = 50,
        before_finished_at: str | None = None,
        ci_before_finished_at: str | None = None,
        cursor_job_id: str | None = None,
        active_ci_workspace_ids: Any = None,
    ) -> list[dict[str, Any]]:
        """Return terminal uncompleted jobs ordered deterministically by oldest finished first."""
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
            raise ValueError("job retention candidate limit must be between 1 and 200")
        values: list[Any] = []
        clauses = [
            "lifecycle IN ('succeeded', 'failed', 'timed_out', 'cancelled', 'interrupted')",
            "finished_at IS NOT NULL",
            "finished_at != ''",
            "(cleanup_state != 'completed' OR (kind = 'ci' AND workspace_authority_digest IS NOT NULL))",
        ]
        if before_finished_at is not None and ci_before_finished_at is not None:
            clauses.append("(finished_at <= ? OR (kind = 'ci' AND finished_at <= ?))")
            values.extend((before_finished_at, ci_before_finished_at))
        elif before_finished_at is not None:
            clauses.append("finished_at <= ?")
            values.append(before_finished_at)
        if cursor_job_id is not None:
            validate_job_id(cursor_job_id)
            cursor = self.connection.execute(
                "SELECT finished_at, accepted_at, job_id FROM jobs WHERE job_id=?",
                (cursor_job_id,),
            ).fetchone()
            if cursor is None:
                raise ValueError("retention candidate cursor is stale")
            cursor_finished, cursor_accepted, cursor_jid = cursor[0], cursor[1], cursor[2]
            if cursor_finished is None or cursor_finished == "":
                raise ValueError("retention candidate cursor lacks finished timestamp")
            clauses.append(
                "(finished_at > ? OR (finished_at = ? AND (accepted_at > ? OR (accepted_at = ? AND job_id > ?))))"
            )
            values.extend((
                cursor_finished,
                cursor_finished,
                cursor_accepted,
                cursor_accepted,
                cursor_jid,
            ))
        where = " WHERE " + " AND ".join(clauses)
        rows = self.connection.execute(
            f"SELECT * FROM jobs{where} ORDER BY finished_at ASC, accepted_at ASC, job_id ASC LIMIT ?",
            (*values, limit),
        ).fetchall()
        return [dict(row) for row in rows]

    def children(self, parent_job_id: str) -> list[dict[str, Any]]:
        """Return one parent's children in stable acceptance order."""
        parent_job_id = validate_job_id(parent_job_id)
        rows = self.connection.execute(
            "SELECT * FROM jobs WHERE parent_job_id=? ORDER BY accepted_at ASC, job_id ASC",
            (parent_job_id,),
        ).fetchall()
        return [dict(row) for row in rows]

    def transition(self, job_id: str, target: Lifecycle | str, *,
                   expected_lifecycles: frozenset[str] | None = None,
                   unless_queue_reason: str | None = None,
                   quiescent_matrix_members: frozenset[str] | None = None,
                   require_unlaunched: bool = False,
                   **fields: Any) -> dict[str, Any]:
        """Move a job to ``target``.

        With ``expected_lifecycles`` (and ``unless_queue_reason``), the move
        happens only while the job is still in one of those lifecycles (and
        does not carry that queue reason), in the same transaction; otherwise
        ``JobTransitionConflict`` is raised and nothing changes.
        """
        target = Lifecycle(target)
        allowed_fields = {"exit_code", "termination_reason", "output_completeness",
                          "cleanup_state", "integrity_sha256", "result_json", "health",
                          "queue_reason", "queue_position"}
        if set(fields) - allowed_fields:
            raise ValueError("unsupported job transition fields")
        with self.transaction(immediate=True) as connection:
            if quiescent_matrix_members is not None:
                members = connection.execute(
                    "SELECT job_id FROM jobs WHERE parent_job_id=?", (job_id,),
                ).fetchall()
                active_descendant = connection.execute(
                    """WITH RECURSIVE descendants(job_id) AS (
                        SELECT job_id FROM jobs WHERE parent_job_id=?
                        UNION
                        SELECT j.job_id FROM jobs j JOIN descendants d ON j.parent_job_id=d.job_id
                    )
                    SELECT 1 FROM descendants d JOIN jobs j ON j.job_id=d.job_id
                    WHERE j.lifecycle NOT IN ('succeeded', 'failed', 'timed_out', 'cancelled', 'interrupted')
                    LIMIT 1""", (job_id,),
                ).fetchone()
                if active_descendant or {member[0] for member in members} != quiescent_matrix_members:
                    raise JobTransitionConflict("matrix membership or lifecycle changed")
            if target in {Lifecycle.SUCCEEDED, Lifecycle.FAILED, Lifecycle.TIMED_OUT,
                          Lifecycle.CANCELLED, Lifecycle.INTERRUPTED} and uncertain_stops(connection, job_id):
                raise ValueError("owned work cessation is uncertain; retain job authority")
            current = connection.execute("SELECT lifecycle, queue_reason FROM jobs WHERE job_id=?", (job_id,)).fetchone()
            if current is None:
                raise _job_not_found(job_id)
            if ((expected_lifecycles is not None and current[0] not in expected_lifecycles)
                    or (unless_queue_reason is not None and current[1] == unless_queue_reason)):
                raise JobTransitionConflict(f"job {job_id!r} is now {current[0]}")
            if require_unlaunched and (
                    (current[1] or "").startswith("sync_generation")
                    or connection.execute(
                        "SELECT 1 FROM workspace_leases WHERE job_id=? UNION ALL "
                        "SELECT 1 FROM host_capacity_leases WHERE job_id=? UNION ALL "
                        "SELECT 1 FROM process_identities WHERE job_id=? LIMIT 1",
                        (job_id, job_id, job_id),
                    ).fetchone() is not None):
                raise JobTransitionConflict("job has launch or admission evidence")
            validate_transition(current[0], target)
            now = _now()
            timing = {}
            if target is Lifecycle.QUEUED: timing["queued_at"] = now
            if target is Lifecycle.RUNNING: timing["started_at"] = now
            if target is Lifecycle.RUNNING:
                fields.setdefault("queue_reason", None)
                fields.setdefault("queue_position", None)
            if target.value in {"succeeded", "failed", "timed_out", "cancelled", "interrupted"}:
                timing["finished_at"] = now
                fields.setdefault("health", Health.TERMINAL.value)
            updates = {"lifecycle": target.value, "updated_at": now, **timing, **fields}
            connection.execute(
                f"UPDATE jobs SET {', '.join(f'{key}=?' for key in updates)} WHERE job_id=?",
                (*updates.values(), job_id),
            )
        return self.get(job_id)

    def set_health(self, job_id: str, health: Health | str, evidence: dict) -> None:
        health = Health(health)
        self.connection.execute("UPDATE jobs SET health=?, updated_at=? WHERE job_id=?",
                                (health.value, _now(), validate_job_id(job_id)))
        self.connection.execute(
            "UPDATE heartbeats SET health_evidence_json=? WHERE job_id=?",
            (json.dumps(evidence, sort_keys=True), job_id),
        )

    def put_process_identity(self, job_id: str, *, host_boot_id: str,
                             supervisor_pid: int, supervisor_start_identity: str,
                             supervisor_nonce_hash: str, child_pid: int | None = None,
                             child_pgid: int | None = None,
                             child_cgroup_path: str | None = None,
                             child_start_identity: str | None = None) -> None:
        now = _now()
        self.connection.execute(
            """INSERT INTO process_identities(job_id, host_boot_id, supervisor_pid,
               supervisor_start_identity, supervisor_nonce_hash, child_pid, child_pgid,
               child_cgroup_path, child_start_identity, recorded_at, last_verified_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(job_id) DO UPDATE SET host_boot_id=excluded.host_boot_id,
               supervisor_pid=excluded.supervisor_pid,
               supervisor_start_identity=excluded.supervisor_start_identity,
               supervisor_nonce_hash=excluded.supervisor_nonce_hash,
               child_pid=excluded.child_pid, child_pgid=excluded.child_pgid,
               child_cgroup_path=excluded.child_cgroup_path,
               child_start_identity=excluded.child_start_identity,
               last_verified_at=excluded.last_verified_at""",
            (job_id, host_boot_id, supervisor_pid, supervisor_start_identity,
             supervisor_nonce_hash, child_pid, child_pgid, child_cgroup_path,
             child_start_identity, now, now),
        )

    def put_heartbeat(self, job_id: str, *, supervisor_at: str,
                      health_evidence: dict, **fields: Any) -> None:
        names = ("child_observed_at", "last_output_at", "last_activity_at",
                 "last_progress_at", "last_metric_at", "metric_digest")
        values = [fields.get(name) for name in names]
        self.connection.execute(
            f"""INSERT INTO heartbeats(job_id, supervisor_at, {', '.join(names)}, health_evidence_json)
                VALUES({', '.join('?' for _ in range(9))})
                ON CONFLICT(job_id) DO UPDATE SET supervisor_at=excluded.supervisor_at,
                {', '.join(f'{name}=COALESCE(excluded.{name}, heartbeats.{name})' for name in names)},
                health_evidence_json=excluded.health_evidence_json""",
            (job_id, supervisor_at, *values, json.dumps(health_evidence, sort_keys=True)),
        )

    def append_event(self, job_id: str, kind: str, payload: dict) -> int:
        with self.transaction(immediate=True) as connection:
            row = connection.execute(
                "SELECT COALESCE(MAX(sequence), -1) + 1 FROM job_events WHERE job_id=?", (job_id,)
            ).fetchone()
            sequence = int(row[0])
            connection.execute(
                "INSERT INTO job_events(job_id, sequence, kind, occurred_at, payload_json) VALUES(?,?,?,?,?)",
                (job_id, sequence, kind, _now(), json.dumps(payload, sort_keys=True)),
            )
        return sequence

    def upsert_output_stream(self, job_id: str, stream: str, *, bytes_stored: int,
                             events_stored: int, next_sequence: int, **fields: Any) -> None:
        if stream not in {"stdout", "stderr", "combined"}:
            raise ValueError("output stream is invalid")
        values = {
            "first_sequence": fields.get("first_sequence", 0), "next_sequence": next_sequence,
            "bytes_stored": bytes_stored, "events_stored": events_stored,
            "segments": fields.get("segments", 0),
            "last_segment_bytes": fields.get("last_segment_bytes", 0),
            "complete": int(fields.get("complete", False)), "sha256": fields.get("sha256"),
            "updated_at": _now(),
        }
        self.connection.execute(
            """INSERT INTO output_streams(job_id, stream, first_sequence, next_sequence,
               bytes_stored, events_stored, segments, last_segment_bytes, complete, sha256, updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(job_id, stream) DO UPDATE SET first_sequence=excluded.first_sequence,
               next_sequence=excluded.next_sequence, bytes_stored=excluded.bytes_stored,
               events_stored=excluded.events_stored, segments=excluded.segments,
               last_segment_bytes=excluded.last_segment_bytes, complete=excluded.complete,
               sha256=excluded.sha256, updated_at=excluded.updated_at""",
            (job_id, stream, *values.values()),
        )

    def upsert_metrics_index(self, job_id: str, *, samples: int, **fields: Any) -> None:
        self.connection.execute(
            """INSERT INTO metrics_index(job_id, samples, first_at, last_at, sha256, complete)
               VALUES(?,?,?,?,?,?) ON CONFLICT(job_id) DO UPDATE SET samples=excluded.samples,
               first_at=excluded.first_at, last_at=excluded.last_at,
               sha256=excluded.sha256, complete=excluded.complete""",
            (job_id, samples, fields.get("first_at"), fields.get("last_at"),
             fields.get("sha256"), int(fields.get("complete", False))),
        )

    def add_artifact(self, job_id: str, *, artifact_id: str, display_name: str,
                     stored_relative_path: str, size_bytes: int, sha256: str,
                     replace: bool = False, **fields: Any) -> None:
        self.connection.execute(
            f"INSERT {'OR REPLACE ' if replace else ''}" + """INTO artifacts(
               artifact_id, job_id, declared_path, stored_relative_path,
               display_name, kind, size_bytes, sha256, media_type, created_at, expires_at,
               status, reason) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (artifact_id, job_id, fields.get("declared_path"), stored_relative_path,
             display_name, fields.get("kind", "file"), size_bytes, sha256,
             fields.get("media_type", "application/octet-stream"), _now(),
             fields.get("expires_at"), fields.get("status", "available"), fields.get("reason")),
        )

    def record_compatibility_differences(self, job_id: str, differences: list[dict] | tuple[dict, ...]) -> None:
        """Persist bounded CI semantic differences alongside the durable child."""
        rows = []
        if len(differences) > MAX_SUBMISSION_ITEMS:
            raise ValueError("compatibility differences exceed the durable snapshot limit")
        for item in differences:
            safe = _safe_difference(item)
            rows.append((validate_job_id(job_id), safe["id"], safe["workflow"],
                         safe["location"], safe["severity"], int(safe["accepted"]),
                         safe["detail"], safe["catalog_version"]))
        with self.transaction(immediate=True) as connection:
            connection.executemany(
                """INSERT OR REPLACE INTO compatibility_differences(
                   job_id, difference_id, workflow_path, location, severity,
                   accepted, detail, catalog_version) VALUES(?,?,?,?,?,?,?,?)""", rows)

    def process_identity(self, job_id: str) -> dict[str, Any] | None:
        """The process row alone, for a check that repeats many times per job.

        ``snapshot`` also lists the artifacts, which scans that whole table:
        about 20 ms per call on a large registry.
        """
        return self._row(self.connection.execute(
            "SELECT * FROM process_identities WHERE job_id=?", (validate_job_id(job_id),)
        ).fetchone())

    def snapshot(self, job_id: str) -> dict[str, Any]:
        job = self.get(job_id)
        process = self._row(self.connection.execute(
            "SELECT * FROM process_identities WHERE job_id=?", (job_id,)
        ).fetchone())
        heartbeat = self._row(self.connection.execute(
            "SELECT * FROM heartbeats WHERE job_id=?", (job_id,)
        ).fetchone())
        if heartbeat:
            heartbeat["health_evidence"] = json.loads(heartbeat.pop("health_evidence_json"))
        output = [dict(row) for row in self.connection.execute(
            "SELECT * FROM output_streams WHERE job_id=? ORDER BY stream", (job_id,)
        ).fetchall()]
        for stream in output:
            stream["available"] = bool(stream.get("available", 1))
        metrics = self._row(self.connection.execute(
            "SELECT * FROM metrics_index WHERE job_id=?", (job_id,)
        ).fetchone())
        if metrics:
            metrics["available"] = bool(metrics.get("available", 1))
        artifacts = [dict(row) for row in self.connection.execute(
            "SELECT * FROM artifacts WHERE job_id=? ORDER BY artifact_id", (job_id,)
        ).fetchall()]
        differences = [dict(row) for row in self.connection.execute(
            "SELECT difference_id, workflow_path, location, severity, accepted, detail, catalog_version "
            "FROM compatibility_differences WHERE job_id=? ORDER BY difference_id, location", (job_id,)
        ).fetchall()]
        return {**job, "process": process, "heartbeat": heartbeat,
                "output": output, "metrics": metrics, "artifacts": artifacts,
                "compatibility_differences": differences,
                "submission": self.submission_snapshot(job_id)}

    def release_leases(self, job_id: str) -> None:
        with self.transaction(immediate=True) as connection:
            if uncertain_stops(connection, job_id):
                raise ValueError("owned work cessation is uncertain; retain job authority")
            from .slot_handover import release_slot
            release_slot(connection, job_id)
            connection.execute("DELETE FROM workspace_leases WHERE job_id=?", (job_id,))
            release_instance(connection, job_id)

    def mark_retained_metadata_unavailable(self, job_id: str, *, logs: bool = False,
                                           artifacts: bool = False,
                                           metrics: bool = False) -> None:
        job_id = validate_job_id(job_id)
        with self.transaction(immediate=True) as connection:
            if logs:
                connection.execute("UPDATE output_streams SET available=0, updated_at=? WHERE job_id=?",
                                   (_now(), job_id))
                # One row per output chunk indexes the removed log files and is
                # never read again; it is what grows the registry. The newest
                # event stays so a later event never reuses a sequence number.
                connection.execute(
                    "DELETE FROM job_events WHERE job_id=? AND kind='output' AND sequence < "
                    "(SELECT MAX(sequence) FROM job_events WHERE job_id=?)", (job_id, job_id))
            if artifacts:
                connection.execute("UPDATE artifacts SET status='expired', reason='cleanup_removed' "
                                   "WHERE job_id=? AND status='available'", (job_id,))
            if metrics:
                connection.execute("UPDATE metrics_index SET available=0 WHERE job_id=?", (job_id,))

    def prune_unavailable_output_events(self, *, limit: int = 10) -> int:
        """Backfill for jobs whose logs were removed before cleanup pruned rows.

        Only a terminal job whose every output stream is already unavailable
        qualifies; the newest event of each stays, as in cleanup. Returns the
        number of jobs pruned (at most ``limit``).
        """
        terminal = tuple(item.value for item in (
            Lifecycle.SUCCEEDED, Lifecycle.FAILED, Lifecycle.TIMED_OUT,
            Lifecycle.CANCELLED, Lifecycle.INTERRUPTED))
        marks = ",".join("?" * len(terminal))
        # On a large registry, finding ten qualifying jobs can scan nearly
        # all output rows. Let running supervisors write during that scan.
        with self.transaction() as connection:
            jobs = [row[0] for row in connection.execute(
                f"SELECT o.job_id FROM output_streams o JOIN jobs j ON j.job_id=o.job_id "
                f"WHERE j.lifecycle IN ({marks}) GROUP BY o.job_id HAVING MAX(o.available)=0 "
                "AND EXISTS (SELECT 1 FROM job_events e WHERE e.job_id=o.job_id AND e.kind='output' "
                "AND e.sequence < (SELECT MAX(sequence) FROM job_events WHERE job_id=o.job_id)) "
                "LIMIT ?", (*terminal, int(limit)))]
        pruned = 0
        for job_id in jobs:
            # Recheck the candidate under a short writer transaction.
            with self.transaction(immediate=True) as connection:
                removed = connection.execute(
                    "DELETE FROM job_events WHERE job_id=? AND kind='output' AND sequence < "
                    "(SELECT MAX(sequence) FROM job_events WHERE job_id=?) "
                    f"AND EXISTS (SELECT 1 FROM jobs WHERE job_id=? AND lifecycle IN ({marks})) "
                    "AND (SELECT MAX(available) FROM output_streams WHERE job_id=?)=0",
                    (job_id, job_id, job_id, *terminal, job_id))
                pruned += bool(removed.rowcount)
        return pruned

    def set_cleanup_state(self, job_id: str, state: str) -> None:
        if not isinstance(state, str) or not state or any(ord(char) < 32 for char in state):
            raise ValueError("cleanup state is invalid")
        self.connection.execute("UPDATE jobs SET cleanup_state=?, updated_at=? WHERE job_id=?",
                                (state, _now(), validate_job_id(job_id)))
