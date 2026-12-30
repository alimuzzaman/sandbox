"""Read durable run history for the web panel and its fixed remote reader."""
from __future__ import annotations

import json
import re
import shlex
import sqlite3
from contextlib import ExitStack, closing
from pathlib import Path
from urllib.parse import parse_qs

from sandbox.services.redaction import redact_structure, redact_text

from .digest import _directory, _end, _log_directory, _open
from ._trace_snapshot import SnapshotBudget, SnapshotMissing, read_connection
from .models import Health, Lifecycle, validate_job_id
from .output import JobOutputStore
from .registry import SCHEMA_VERSION
from .storage import JobStorage
from .timing import _timestamp, job_timing


PATH = "/api/runs"
DEFAULT_LIMIT = 30
MAX_LIMIT = 100
OUTPUT_BYTES = 8192
INDEX_BYTES = 32_768
WIRE_SCHEMA = 1
WIRE_BYTES = 160 * 1024
REMOTE_TIMEOUT = 12
PYTHON_ARGS = ("-E", "-s", "-B", "-m", "sandbox.jobs.panel_runs")
_REMOTE_UNSUPPORTED = 66

_ERRORS = {
    "invalid_run_query": (400, "Invalid run query."),
    "remote_not_found": (404, "No such remote."),
    "job_not_found": (404, "No such run."),
    "runs_unavailable": (503, "Run history is unavailable."),
    "remote_runs_unsupported": (503, "This remote does not support the Runs reader."),
}


def _error(code: str) -> tuple[int, dict]:
    status, message = _ERRORS[code]
    return status, {"ok": False, "code": code, "error": message}


def _limit(value: str) -> int:
    if not re.fullmatch(r"[1-9][0-9]{0,2}", value) or int(value) > MAX_LIMIT:
        raise ValueError("run limit is invalid")
    return int(value)


def reader_selection(selected: str, page_size: str) -> tuple[str | None, int]:
    return (None if selected == "-" else validate_job_id(selected), _limit(page_size))


def _code(value):
    if (isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}", value)
            and redact_text(value) == value):
        return value
    return None


def _summary(row: dict, host: str) -> dict:
    state = Lifecycle(row["lifecycle"]).value
    health = row.get("health")
    timestamps = {}
    for key in ("accepted_at", "queued_at", "started_at", "finished_at"):
        stamp = _timestamp(row.get(key))
        timestamps[key] = stamp.isoformat() if stamp is not None else None
    return {
        "job_id": validate_job_id(row["job_id"]),
        "host": host,
        "kind": _code(row.get("kind")),
        "lifecycle_state": state,
        "health": health if health in {item.value for item in Health} else None,
        "queue_reason": _code(row.get("queue_reason")) if state == "queued" else None,
        "queue_position": _integer(row.get("queue_position"), minimum=1) if state == "queued" else None,
        "exit_code": _integer(row.get("exit_code")),
        **timestamps,
        "operation": None,
        "timing": None,
        **job_timing(row),
    }


def _integer(value, *, minimum=-(2 ** 31)):
    return value if type(value) is int and minimum <= value < 2 ** 31 else None


def _event_bytes(output: int, stream: str, offset: int, size: int) -> bytes:
    """Read a bounded slice using the existing segmented or legacy layout."""
    with ExitStack() as stack:
        try:
            directory = stack.enter_context(_directory(stream, output))
        except FileNotFoundError:
            with _open(f"{stream}.bin", output) as file:
                file.seek(offset)
                return file.read(size)
        segment_size = JobOutputStore.segment_bytes
        segment, start = divmod(offset, segment_size)
        with _open(f"{segment:08d}.bin", directory) as file:
            file.seek(start)
            first = file.read(min(size, segment_size - start))
        if len(first) == size:
            return first
        with _open(f"{segment + 1:08d}.bin", directory) as file:
            return first + file.read(size - len(first))


def _output_view(data: str, *, available: bool, truncated: bool) -> dict:
    lines = []
    for line in data.splitlines(keepends=True):
        if line.lstrip().startswith(("{", "[")):
            try:
                parsed = json.loads(line)
                redacted = redact_structure(parsed, shown_log=True)
                if redacted != parsed:
                    line = json.dumps(redacted) + ("\n" if line.endswith("\n") else "")
            except (ValueError, RecursionError):
                pass
        lines.append(line)
    sanitized = redact_text("".join(lines), shown_log=True)
    encoded = sanitized.encode("utf-8", "replace")
    if len(encoded) > OUTPUT_BYTES:
        encoded = encoded[-OUTPUT_BYTES:].partition(b"\n")[2]
        truncated = True
    return {"text": encoded.decode("utf-8", "replace"), "available": available, "truncated": truncated}


def _diagnostic(storage: JobStorage, job_id: str) -> dict:
    """Read the newest retained combined events using owner-only file handles."""
    chunks = []
    room = OUTPUT_BYTES
    try:
        with _log_directory(storage, job_id) as output:
            try:
                index, size = _end("combined.jsonl", output, INDEX_BYTES)
            except FileNotFoundError:
                return _output_view("", available=True, truncated=False)
            head_cut = len(index) < size
            if head_cut:
                index = index.partition(b"\n")[2]
            # A concurrent append may not have published its final newline yet.
            complete, _, pending = index.rpartition(b"\n")
            for line in reversed(complete.splitlines()):
                event = json.loads(line)
                stream, offset, length = event["stream"], event["offset"], event["size"]
                if (stream not in ("stdout", "stderr") or type(offset) is not int or offset < 0
                        or type(length) is not int or length <= 0 or offset + length >= 2 ** 63):
                    raise ValueError("invalid output index")
                if not room:
                    head_cut = True
                    break
                read = min(room, length)
                data = _event_bytes(output, stream, offset + length - read, read)
                if len(data) != read:
                    raise OSError("output changed during observation")
                chunks.append(data)
                room -= read
                head_cut |= read < length
    except (KeyError, OSError, TypeError, ValueError, RecursionError):
        return _output_view("", available=False, truncated=False)
    data = b"".join(reversed(chunks))
    if head_cut:
        # An omitted prefix may have held a credential label.
        data = data.partition(b"\n")[2]
    return _output_view(data.decode("utf-8", "replace"), available=True,
                        truncated=head_cut or bool(pending))


def _local_view(runtime: Path, job_id: str | None, limit: int, host: str) -> tuple[int, dict]:
    try:
        runtime = runtime.resolve()
        ledger = runtime / "jobs" / "registry.sqlite3"
        try:
            ledger_mode = ledger.lstat().st_mode
        except FileNotFoundError:
            raise SnapshotMissing() from None
        if ledger_mode & 0o022:
            return _error("runs_unavailable")
        rows = [("schema_meta", "key", "schema_version")]
        if job_id is not None:
            rows.append(("jobs", "job_id", job_id))
        with closing(read_connection(ledger, budget=SnapshotBudget(), rows=rows,
                                     newest_jobs=limit if job_id is None else None)) as connection:
            schema = connection.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone()
            if schema is None or schema[0] != str(SCHEMA_VERSION):
                return _error("runs_unavailable")
            if job_id is None:
                jobs = [_summary(dict(row), host) for row in connection.execute(
                    "SELECT * FROM jobs ORDER BY accepted_at DESC, job_id DESC")]
                return 200, {"ok": True, "host": host, "jobs": jobs}
            row = connection.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
            if row is None:
                return _error("job_not_found")
            job = _summary(dict(row), host)
        try:
            output = _diagnostic(JobStorage.open_existing(runtime), job_id)
        except (OSError, ValueError):
            output = _output_view("", available=False, truncated=False)
        return 200, {"ok": True, "host": host, "job": job, "output": output}
    except SnapshotMissing:
        if job_id is None:
            return 200, {"ok": True, "host": host, "jobs": []}
        return _error("job_not_found")
    except (OSError, sqlite3.Error, ValueError):
        return _error("runs_unavailable")


def _remote_command(selection: list[str]) -> str:
    # One bounded Sandbox SSH call, using the registered account's active release.
    # A hex frame stays intact through the SSH runner's text redaction pass.
    args = shlex.join((*PYTHON_ARGS, *selection))
    return (
        'CDPATH= cd -P "${SANDBOX_HOME:-$HOME/sandbox}/sb-src" || exit 66; '
        'test -f sandbox/jobs/panel_runs.py || exit 66; '
        'if test -x .cli-venv/bin/python; then exec .cli-venv/bin/python ' + args
        + '; fi; exec python3 ' + args
    )


def _remote_frame(stdout: str, name: str, job_id: str | None, limit: int) -> tuple[int, dict] | None:
    try:
        if len(stdout) > WIRE_BYTES:
            return None
        frame = json.loads(bytes.fromhex(stdout.strip()))
        if type(frame.get("schema")) is not int or frame["schema"] != WIRE_SCHEMA:
            return _error("remote_runs_unsupported")
        status, body = frame["status"], frame["body"]
        if type(status) is not int:
            return None
        if status == 404 and job_id is not None and body.get("code") == "job_not_found":
            return _error("job_not_found")
        if status == 503 and body.get("code") == "runs_unavailable":
            return _error("runs_unavailable")
        if status != 200 or body.get("ok") is not True:
            return None
        if job_id is None:
            rows = body["jobs"]
            if not isinstance(rows, list) or len(rows) > limit:
                return None
            jobs = [_summary({**row, "lifecycle": row["lifecycle_state"]}, name) for row in rows]
            return 200, {"ok": True, "host": name, "jobs": jobs}
        row, output = body["job"], body["output"]
        if (row["job_id"] != job_id or not isinstance(output["text"], str)
                or type(output["available"]) is not bool or type(output["truncated"]) is not bool):
            return None
        text = output["text"] if output["available"] else ""
        return 200, {"ok": True, "host": name,
                     "job": _summary({**row, "lifecycle": row["lifecycle_state"]}, name),
                     "output": _output_view(text, available=output["available"],
                                            truncated=output["truncated"])}
    except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
        return None


def _remote_view(entry: dict, name: str, job_id: str | None, limit: int) -> tuple[int, dict]:
    from sandbox.core import _remote
    from sandbox.remote_runtime import job_read

    selection = [str(WIRE_SCHEMA), job_id or "-", str(limit)]
    control = job_read.read(entry, [job_read.RUNS_COMMAND, *selection],
                            timeout=REMOTE_TIMEOUT, request=_remote._remote_control_request)
    if control is not None and control.returncode == 0:
        view = _remote_frame(control.stdout, name, job_id, limit)
        if view is not None and view[1].get("code") != "remote_runs_unsupported":
            return view

    result = _remote.ssh_run_bounded(entry, _remote_command(selection),
                                     timeout=REMOTE_TIMEOUT, max_output=WIRE_BYTES)
    if result.termination_reason or result.stdout_truncated or result.stderr_truncated:
        return _error("runs_unavailable")
    if result.returncode == _REMOTE_UNSUPPORTED:
        return _error("remote_runs_unsupported")
    if result.returncode == 0:
        return _remote_frame(result.stdout, name, job_id, limit) or _error("runs_unavailable")
    return _error("runs_unavailable")


def view(path: str, query: str, *, this_server: str | None = None,
         hosts_control_service=None) -> tuple[int, dict]:
    """Validate before any target lookup, then observe exactly one ledger."""
    from sandbox.core import _paths, _remote

    try:
        job_id = None if path == PATH else validate_job_id(path[len(PATH) + 1:])
        options = parse_qs(query, keep_blank_values=True, strict_parsing=True, max_num_fields=2)
        if (any(len(values) != 1 for values in options.values())
                or set(options) - ({"remote", "limit"} if job_id is None else {"remote"})):
            raise ValueError("unsupported run query")
        limit = _limit(options["limit"][0]) if "limit" in options else DEFAULT_LIMIT
        name = None
        if "remote" in options:
            value = options["remote"][0]
            if len(value) > 64 or _remote.validate_remote_name(value) != value:
                raise ValueError("invalid remote name")
            name = value
    except ValueError:
        return _error("invalid_run_query")
    try:
        if name is None:
            return _local_view(_paths.RUNTIME_DIR, job_id, limit, "local")
        entry = _remote.get_remote(name, adopt_joined=False)
        if entry is None:
            if name == this_server and hosts_control_service is not None and hosts_control_service():
                return _local_view(_paths.RUNTIME_DIR, job_id, limit, name)
            return _error("remote_not_found")
        if not isinstance(entry, dict) or not entry.get("provisioned"):
            return _error("runs_unavailable")
        return _remote_view(entry, name, job_id, limit)
    except (OSError, RuntimeError, ValueError):
        return _error("runs_unavailable")


def _remote_main(schema: str, selected: str, page_size: str) -> None:
    from sandbox.core._paths import RUNTIME_DIR

    if schema != str(WIRE_SCHEMA):
        raise SystemExit(_REMOTE_UNSUPPORTED)
    try:
        job_id, limit = reader_selection(selected, page_size)
    except ValueError:
        raise SystemExit(64) from None
    status, body = _local_view(RUNTIME_DIR, job_id, limit, "local")
    payload = json.dumps({"schema": WIRE_SCHEMA, "status": status, "body": body},
                         ensure_ascii=False, separators=(",", ":")).encode()
    if len(payload) * 2 + 1 > WIRE_BYTES:
        raise SystemExit(65)
    print(payload.hex())


if __name__ == "__main__":
    import signal
    import sys

    if len(sys.argv) != 4:
        raise SystemExit(64)
    signal.alarm(REMOTE_TIMEOUT - 2)
    _remote_main(*sys.argv[1:])
