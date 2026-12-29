"""Job reads over the control service: one HTTP request instead of one SSH login.

At a 200 ms ping an SSH login to a joined remote takes 1.6 s, and a job read is
one short command. The control service already serves the same job data to the
same tailnet members (the ``job_*`` tools on ``/mcp``), so it runs the same
installed ``sb`` here and returns what it printed.

The dashboard Runs projection uses a fixed private reader on the same route.
The answer is used only when it names the machine and the service that this
registration recorded. In every other case the caller asks over SSH, as before:
an older server, a refused or lost request, another machine, a busy service.
Only commands that change nothing may be asked twice, so only those are allowed.
"""
from __future__ import annotations

import base64
import json
import os
import pwd
import re
import signal
import subprocess
import sys
import time
import zlib
from pathlib import Path

from sandbox.commands.manifest import JOB_READ_COMMANDS
from sandbox.jobs.models import MAX_OUTPUT_WAIT_SECONDS

PATH = "/job-read"
SCHEMA = 1
RUNS_COMMAND = "job-panel-runs"
# What RemoteJobTransport sends. Never --remote, --output-file, --project-dir or --wait.
OPTIONS = frozenset({
    "--json", "--limit", "--project-identity", "--workspace", "--active-only", "--lifecycle",
    "--kind", "--cursor-job-id", "--stream", "--cursor", "--offset", "--tail-bytes", "--lines",
    "--since", "--max-bytes", "--wait-seconds", "--encoding", "--profile",
})
MAX_RUNNING = 16
MAX_OUTPUT_BYTES = 8 * 1024 * 1024
# Both come on top of the wait a read asks for. The client gives up first and
# asks over SSH, so the server must not keep working on that read for long.
REPLY_SECONDS = 3
RUN_SECONDS = 10
RETRY_SECONDS = 60
_HEX24 = re.compile(r"[0-9a-f]{24}")


def pack(stdout: str, stderr: str) -> str:
    """Compressed, because at a long ping every 14 KB or so costs another round trip."""
    return base64.b64encode(zlib.compress(json.dumps([stdout, stderr]).encode(), 1)).decode()


def unpack(output, *, max_output_bytes: int = MAX_OUTPUT_BYTES) -> tuple[str, str]:
    if not isinstance(output, str):
        raise ValueError("no output")
    unpacker = zlib.decompressobj()
    try:
        # JSON escapes make the text longer, at most six times.
        text = unpacker.decompress(base64.b64decode(output, validate=True), 6 * max_output_bytes + 64)
    except zlib.error as exc:
        raise ValueError("damaged output") from exc
    parts = json.loads(text) if unpacker.eof else None
    if not isinstance(parts, list) or [type(part) for part in parts] != [str, str]:
        raise ValueError("damaged output")
    return parts[0], parts[1]


class ReadRefused(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


# ---------------------------------------------------------------- server

_running = 0


def checked_argv(body) -> list[str]:
    argv = body.get("argv") if isinstance(body, dict) else None
    if (not isinstance(argv, list) or not 2 <= len(argv) <= 40
            or any(not isinstance(item, str) or not item or len(item) > 4096 or "\0" in item
                   for item in argv)):
        raise ReadRefused(400, "not a job read")
    if argv[0] == RUNS_COMMAND:
        from sandbox.jobs import panel_runs

        if set(body) != {"argv"} or len(argv) != 4 or argv[1] != str(panel_runs.WIRE_SCHEMA):
            raise ReadRefused(400, "unsupported Runs request")
        try:
            panel_runs.reader_selection(argv[2], argv[3])
        except ValueError:
            raise ReadRefused(400, "invalid Runs request") from None
    elif (argv[0] not in JOB_READ_COMMANDS or "--json" not in argv
          or any(item.startswith("-") and item not in OPTIONS for item in argv)):
        raise ReadRefused(400, "not a job read")
    return argv


def requested_wait(argv: list[str]) -> int:
    if "--wait-seconds" not in argv:
        return 0
    value = [*argv, ""][argv.index("--wait-seconds") + 1]
    return min(max(int(value), 0), MAX_OUTPUT_WAIT_SECONDS)


async def serve(body, *, home: Path, marker: str, target_identity: str) -> dict:
    """Run one job read from this account's installed Sandbox release."""
    global _running
    argv = checked_argv(body)
    try:
        limit = requested_wait(argv) + RUN_SECONDS
    except ValueError:
        raise ReadRefused(400, "not a job read") from None
    account = pwd.getpwuid(os.getuid())
    if Path(home) != Path(account.pw_dir) / "sandbox":
        raise ReadRefused(404, "an SSH login may use another Sandbox home")
    if _running >= MAX_RUNNING:
        raise ReadRefused(503, "too many job reads")
    runs = argv[0] == RUNS_COMMAND
    _running += 1
    try:
        source = Path(home) / "sb-src"
        max_output = MAX_OUTPUT_BYTES
        if runs:
            from sandbox.jobs import panel_runs

            python = source / ".cli-venv" / "bin" / "python"
            interpreter = str(python) if os.access(python, os.X_OK) else sys.executable
            code, out, err = await _run([interpreter, *panel_runs.PYTHON_ARGS, *argv[1:]],
                                        account, limit, source=source)
            max_output = panel_runs.WIRE_BYTES
        else:
            code, out, err = await _run([str(source / "sb"), *argv], account, limit)
    finally:
        _running -= 1
    if len(out) + len(err) > max_output:
        raise ReadRefused(413, "the result is too large")
    return {"job_read_schema": SCHEMA, "account": account.pw_name, "ownership_marker": marker,
            "target_identity": target_identity, "returncode": code,
            "output": pack(out.decode("utf-8", "replace"), "" if runs else err.decode("utf-8", "replace"))}


async def _run(command: list[str], account, limit: float, *, source: Path | None = None) -> tuple[int, bytes, bytes]:
    import asyncio  # Only the server needs it; it would slow every client start.

    # A login's environment: the service's own holds the control token.
    environment = {"HOME": account.pw_dir, "USER": account.pw_name, "LOGNAME": account.pw_name,
                   "PATH": os.environ.get("PATH", os.defpath), "LANG": "C.UTF-8"}
    if source is not None:
        environment["SANDBOX_HOME"] = str(source.parent)
    process = await asyncio.create_subprocess_exec(
        *command, cwd=source or account.pw_dir, env=environment, start_new_session=True,
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(process.communicate(), limit)
    except TimeoutError:
        raise ReadRefused(504, "the job read took too long") from None
    finally:
        if process.returncode is None:
            os.killpg(process.pid, signal.SIGKILL)
            await process.wait()
    return process.returncode, out, err


# ---------------------------------------------------------------- client

_retry_at: dict[tuple, float] = {}


def read(remote, argv: list[str], *, timeout: float, request) -> subprocess.CompletedProcess | None:
    """The finished command as SSH would return it, or None: ask over SSH."""
    # Other remotes keep their SSH connection open between commands already.
    if not isinstance(remote, dict) or remote.get("joined") is not True or not argv:
        return None
    runs = argv[0] == RUNS_COMMAND
    if not runs and argv[0] not in JOB_READ_COMMANDS:
        return None
    service = remote.get("mcp_service")
    target = remote.get("control_identity")
    if not isinstance(service, dict) or not isinstance(target, dict):
        return None
    marker = service.get("ownership_marker")
    identity = target.get("target_identity")
    account = str(remote.get("ssh") or "").rpartition("@")[0]
    if not account or any(not isinstance(pin, str) or not _HEX24.fullmatch(pin)
                          for pin in (marker, identity)):
        return None
    # Older services can support the original job reads without the Runs reader.
    url = remote.get("control_url")
    if not isinstance(url, str):
        return None
    key = (url, marker, identity, runs)
    if time.monotonic() < _retry_at.get(key, 0):
        return None
    expected = {"job_read_schema": SCHEMA, "account": account, "ownership_marker": marker,
                "target_identity": identity}
    try:
        answer = request(remote, PATH, timeout=min(timeout, requested_wait(argv) + REPLY_SECONDS),
                         payload={"argv": list(argv)})
        if (not isinstance(answer, dict) or any(answer.get(name) != value for name, value in expected.items())
                or type(answer.get("returncode")) is not int):
            raise ValueError("not the recorded service")
        max_output = MAX_OUTPUT_BYTES
        if runs:
            from sandbox.jobs.panel_runs import WIRE_BYTES

            max_output = WIRE_BYTES
        stdout, stderr = unpack(answer.get("output"), max_output_bytes=max_output)
    except (RuntimeError, OSError, ValueError, RecursionError):
        _retry_at[key] = time.monotonic() + RETRY_SECONDS
        return None
    return subprocess.CompletedProcess(list(argv), answer["returncode"], stdout, stderr)
