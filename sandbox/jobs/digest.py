"""A short digest of a finished job's log, written beside the log.

The supervisor calls ``run`` on the machine that ran the job, after the end of
the job is recorded and its slot is free. ``run`` gives a child process a few
seconds for it. Whatever goes wrong there, the job's result stands and a status
reads as it does without a digest.

The digest quotes the log and judges nothing. For a job that did not succeed it
has the names of the failed tests with their first error line, the last summary
lines the test runners printed, the last error lines, and the end of the log.
For a job that succeeded it has only the summary lines. The verdict is the job's
own state and exit code.

The runners are the ones durable jobs run (checked against retained logs,
2026-12-22): PHPUnit, Vitest, Python unittest, Node's test runner, Playwright.
"""

from __future__ import annotations

import json
import os
import re
import signal
import stat
import subprocess
import sys
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import BinaryIO, Iterable, Iterator

from sandbox.services.redaction import redact_text

from .registry import JobRepository
from .storage import JobStorage

FIELD = "log_digest"
FILE = "digest.json"
FILE_BYTES = 4_096
CUT = "only the end of the log was read"
MORE = "  (more in the log)"

# Read per stream; longer lines are cut before any pattern sees them.
STREAM_BYTES = 1_048_576
STREAM_LINES = 20_000
LINE_CHARS = 1_000
SHOWN_CHARS = 200
SHOWN_BYTES = 600  # Of one line in the file, where a character can take six.
NAMES, SUMMARIES, ERRORS = 40, 18, 8
LAST_LINES, LAST_BYTES = 5, 65_536
# For the whole step; the supervisor then ends as if there were no digest.
DEADLINE_SECONDS = 5

_TERMINAL = frozenset({"succeeded", "failed", "timed_out", "cancelled", "interrupted"})
# The stored log has lost the escape byte itself, so "[31m" is what is left of a
# colour. A duration such as "[9m56.1s]" is not one.
_ANSI = re.compile(r"\x1b\[[0-9;?]{0,16}[A-Za-z]|\[\d{1,3}(?:;\d{1,3}){0,5}m(?![\d.]{1,12}s\])")
_ACT_PREFIX = re.compile(r"\[[^\]/]*/[^\]]*\] +(?:\| ?)?")
_SUMMARY = re.compile(
    r"OK \(\d+ tests?, \d+ assertions?\)|OK, but .+|Tests: \d+, Assertions: \d+.*\.|No tests executed!"
    r"|Ran \d+ tests? in [\d.]+s"
    r"|[#ℹ] (?:tests|pass|fail|cancelled|skipped|todo) \d+"
    r"| *(?:Test Files|Tests|(?:Type )?Errors) +(?:\d+ [a-z].*|no tests)"
    r"|  \d+ (?:failed|flaky|interrupted|skipped|did not run|passed)(?: \([\d.]+\w+\))?")
_UNITTEST_END = re.compile(r"(?:OK|FAILED|NO TESTS RAN)(?: \(.+\))?")
_PHPUNIT_SECTION = re.compile(r"There (?:was|were) \d+ (.+):")
# The group that matched names the runner, which says where its error line is.
_NAME = re.compile(
    r"\d+\) (?P<phpunit>[\w\\]+::\w.*)| ?✘ (?P<testdox>\D.*)|(?:FAIL|ERROR): (?P<unittest>\S+ \(.+\).*)"
    r"| {0,4}FAIL +(?P<vitest>\S.*)| *not ok \d+ - (?P<tap>.+)| *✖ (?P<spec>.+) \([\d.]+ms\)"
    r"|  \d+\) (?P<playwright>\S.* › .+)")
_SKIPPED = re.compile(r" # (?:SKIP|TODO)\b", re.I)
_EXCEPTION = re.compile(r"[A-Za-z_][\w.]*(?:: .*)?")
_ERROR = re.compile(
    r"^(?:error|fatal|ERROR): \S|^\s*(?:\d{1,9} )?(?:(?:Uncaught )?[\w.\\]*(?:Error|Exception)\b[^:\n]{0,40}: \S"
    r"|(?:PHP )?(?:Fatal|Parse) error: |npm (?:ERR!|error) \S|Failed asserting that |❌  Failure - )"
    r"|\berror TS\d{1,9}: |^Call to undefined ")


# -- written once, by the job's supervisor ------------------------------------

def run(descriptor_path: str | Path) -> None:
    """Make the digest of the job that just ended in a child process. Never raises.

    A blocked read or write can only be ended from outside, and a child that a
    kill does not end at once is left behind: the supervisor does not wait.
    """
    with suppress(Exception):
        child = subprocess.Popen(
            [sys.executable, "-m", "sandbox.jobs.digest", str(descriptor_path)], cwd=Path(__file__).parents[2],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            child.wait(DEADLINE_SECONDS)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait(.2)


def write(descriptor_path: str | Path) -> None:
    descriptor = json.loads(Path(descriptor_path).read_text())
    storage = JobStorage.open_existing(
        descriptor["runtime_dir"], free_disk_reserve=descriptor.get("free_disk_reserve", 0))
    # One handle for all of it: after a clean-up it names a removed directory, where nothing can be made.
    with _log_directory(storage, descriptor["job_id"]) as output:
        repository = JobRepository.open_existing(descriptor["registry_path"])
        try:
            row = repository.get(descriptor["job_id"])
        finally:
            repository.close()
        if row["lifecycle"] not in _TERMINAL:
            return
        result = json.loads(row["result_json"] or "{}")
        whole = row["output_completeness"] == "complete" and not (
            result.get("stdout_truncated") or result.get("stderr_truncated"))
        failed = row["lifecycle"] != "succeeded"
        logs = {stream: _tail(output, stream) for stream in ("stdout", "stderr")}
        text = make(list(logs.values()), failed=failed, whole=whole, newest=_newest(output, logs) if failed else b"",
                    secrets=descriptor.get("redaction_secrets", ()))
        if text or failed:  # An empty one tells a wait that nothing was found.
            payload = (json.dumps(text) + "\n").encode()
            storage.require_capacity(len(payload))
            _publish(output, payload)


def _publish(output: int, payload: bytes) -> None:
    temporary = f".{FILE}.{os.getpid()}"
    handle = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=output)
    try:
        with open(handle, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.rename(temporary, FILE, src_dir_fd=output, dst_dir_fd=output)
    except BaseException:
        with suppress(OSError):
            os.unlink(temporary, dir_fd=output)
        raise


@contextmanager
def _directory(name: str | Path, parent: int | None = None) -> Iterator[int]:
    handle = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        yield handle
    finally:
        os.close(handle)


@contextmanager
def _log_directory(storage: JobStorage, job_id: str) -> Iterator[int]:
    """The job's own ``output`` directory; a link on the way there is refused."""
    with _directory(storage.root) as root, _directory(storage.job_dir(job_id).name, root) as job, \
            _directory("output", job) as output:
        yield output


def _open(name: str, directory: int) -> BinaryIO:
    """A regular file of this user; a link, a pipe or a device is refused without waiting on it."""
    stream = open(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory), "rb")
    info = os.fstat(stream.fileno())
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
        stream.close()
        raise OSError("not a regular file of this user")
    return stream


def _end(name: str, directory: int, room: int) -> tuple[bytes, int]:
    """(the newest bytes of a file, its size)."""
    with _open(name, directory) as stream:
        size = os.fstat(stream.fileno()).st_size
        stream.seek(max(0, size - room))
        return stream.read(min(room, size)), size


def _tail(output: int, stream: str) -> tuple[bytes, int]:
    """(the newest bytes of one stream, the size of all of it)."""
    chunks, room, total = [], STREAM_BYTES, 0
    with suppress(FileNotFoundError), _directory(stream, output) as directory:
        for name in sorted((name for name in os.listdir(directory) if name.endswith(".bin")), reverse=True):
            chunk, size = _end(name, directory, room)
            chunks.insert(0, chunk)
            room -= len(chunk)
            total += size
    return b"".join(chunks), total


def _newest(output: int, logs: dict[str, tuple[bytes, int]]) -> bytes:
    """The newest bytes of both streams in the order they were written."""
    chunks, room = [], LAST_BYTES
    try:
        index, _ = _end("combined.jsonl", output, LAST_BYTES)
    except FileNotFoundError:
        return b""  # The job printed nothing.
    for line in reversed(index.splitlines()):
        try:
            event = json.loads(line)
        except ValueError:
            break  # The cut start of the index.
        data, total = logs[event["stream"]]
        start = event["offset"] - (total - len(data))
        if start < 0 or room <= 0:
            break
        chunks.append(data[start:start + event["size"]])
        room -= event["size"]
    else:
        return b"".join(reversed(chunks))
    return b"".join(reversed(chunks)).partition(b"\n")[2]  # The first line may lack its start.


def make(streams: Iterable[tuple[bytes, int]], *, failed: bool, whole: bool = True, newest: bytes = b"",
         secrets: Iterable[str | bytes] = ()) -> str:
    """The digest text; empty when the log has nothing to quote."""
    hidden = _exact_values(secrets)
    names: dict[str, str | None] = {}
    summaries: list[str] = []
    errors: dict[str, None] = {}
    last: list[str] = []
    for raw, size in streams:
        lines, complete = _lines(raw, len(raw) == size, hidden)
        whole = whole and complete
        _read(lines, names, summaries, errors)
        last += _last(lines)
    parts = []
    if failed:
        rows = ["  " + _short(name) + (f"\n    {_short(message)}" if message else "")
                for name, message in names.items()]
        parts += _section("failed tests named in the log:", rows, 1_350)
    parts += _section("last test summary lines in the log:", [_printable(line) for line in summaries],
                      800, newest=True)
    if failed:
        told = set(names.values())
        parts += _section("last error lines in the log:",
                          ["  " + _short(line) for line in errors if line not in told], 650, newest=True)
    if parts and failed:
        said = {line.strip() for part in parts for line in part.split("\n")}
        # One JSON line can be longer than ``newest``; the end of the streams has it decoded.
        last = _last(_lines(newest, True, hidden)[0]) or last
        parts += _section("last lines of the log:", [f"  {line}" for line in map(_short, last[-LAST_LINES:])
                                                     if line not in said], 1_000, newest=True)
    if parts and not whole:
        parts.insert(0, CUT)
    # Once more on what is written: joining or cutting a line can form a new match.
    text = redact_text("\n".join(parts), exact_values=hidden, shown_log=True)
    while len(json.dumps(text)) >= FILE_BYTES:
        text = text.rpartition("\n")[0]
    return text


def _lines(raw: bytes, complete: bool, hidden: tuple[str, ...]) -> tuple[list[str], bool]:
    """(the newest lines, decoded and then redacted, whether that is all of them)."""
    text = raw.decode("utf-8", "replace")
    if not complete:
        # The first line lost its start: a secret in it would not match any more.
        text = text.partition("\n")[2]
    newest = text.rsplit("\n", STREAM_LINES)
    complete = complete and len(newest) <= STREAM_LINES
    lines = []
    for line in newest[-STREAM_LINES:]:
        decoded, cut = _decoded(line)
        lines += decoded
        complete = complete and not cut
    text = _ANSI.sub("", "\n".join(lines)).replace("\r\n", "\n").replace("\r", "\n")
    lines = redact_text(text, exact_values=hidden, shown_log=True).split("\n")
    return lines[-STREAM_LINES:], complete and len(lines) <= STREAM_LINES


def _last(lines: list[str]) -> list[str]:
    found: list[str] = []
    for line in reversed(lines):
        if len(found) == LAST_LINES:
            break
        if line.strip():
            found.insert(0, line)
    return found


def _exact_values(secrets: Iterable[str | bytes]) -> tuple[str, ...]:
    """Every form the job's secrets can still have in text that was decoded once."""
    values: set[str] = set()
    for secret in secrets:
        text = secret.decode("utf-8", "replace") if isinstance(secret, bytes) else str(secret)
        # A line of a multi-line secret, for a log whose start cuts the secret.
        forms = {text, text.replace("\r\n", "\n"), *(line for line in text.splitlines() if len(line) >= 8)}
        for form in tuple(forms):
            for ascii_only in (True, False):
                escaped = json.dumps(form, ensure_ascii=ascii_only)[1:-1]
                forms |= {escaped, escaped.replace("/", "\\/")}
        values |= forms
    return tuple(value for value in values if value)


def _decoded(line: str) -> tuple[list[str], bool]:
    """(the lines inside a Sandbox result printed as one JSON line, whether it cut them)."""
    if line.startswith("{") and ('"output": "' in line or '"ok": false' in line):
        try:
            found = list(_quoted(json.loads(line)))
        except (ValueError, RecursionError):
            return [line], False
        return [*(text for text in found if text is not None), ""], None in found
    return [line], False


def _quoted(value: object) -> Iterator[str | None]:
    """Each ``output`` and ``error`` text in the result; None for an output that was cut."""
    if isinstance(value, list):
        for item in value:
            yield from _quoted(item)
    elif isinstance(value, dict):
        for item in value.values():
            if isinstance(item, (dict, list)):
                yield from _quoted(item)
        if isinstance(value.get("output"), str):
            lines = [_ACT_PREFIX.sub("", line, count=1) if line.startswith("[") else line
                     for line in value["output"].split("\n")]
            yield from lines[:-1]
            # The end of a cell that was stopped may be cut inside a number.
            if not (value.get("error") and lines[-1][-1:].isdigit() and _SUMMARY.fullmatch(lines[-1])):
                yield lines[-1]
        if value.get("output_cut"):
            yield None
        if isinstance(value.get("error"), str):
            code = value.get("code")
            yield f"error: {code}: {value['error']}" if isinstance(code, str) else f"error: {value['error']}"


def _read(lines: list[str], names: dict, summaries: list, errors: dict) -> None:
    """One pass over one stream."""
    waiting = None  # (failed test, runner): its first error line is still to come
    traced = failing = flaky = ran = False
    for number, line in enumerate(lines, 1):
        line = line[:LINE_CHARS].rstrip()
        if not line:
            continue
        # The last line has no newline: it may be cut inside a name or a number.
        ended = number < len(lines)
        if ended and (_SUMMARY.fullmatch(line) or ran and _UNITTEST_END.fullmatch(line)):
            summaries.append(line)
            del summaries[:-SUMMARIES - 1]
            ran, flaky = line.startswith("Ran "), " flaky" in line
            waiting, failing = None, False
            continue
        ran = False
        name = _NAME.fullmatch(line) if ended else None
        if name and not _SKIPPED.search(line):
            runner = name.lastgroup
            waiting = None
            # PHPUnit numbers skipped and risky tests like failures; its heading tells them apart.
            if (runner != "phpunit" or failing) and len(names) <= NAMES:
                waiting, traced = (name[runner].rstrip(" ─"), runner), False
                names.setdefault(waiting[0], None)
            continue
        flaky = flaky and line.startswith("    ")
        if flaky:
            names.pop(line.strip(" ─"), None)  # It passed when Playwright ran it again.
            continue
        if heading := _PHPUNIT_SECTION.fullmatch(line):
            waiting, failing = None, heading[1].removeprefix("PHPUnit ").rstrip("s") in ("failure", "error")
            continue
        if waiting:
            name, runner = waiting
            message = line.strip(" │")
            if runner == "unittest":
                traced = traced or line.startswith("  File ")
                message = line if traced and _EXCEPTION.fullmatch(line) else ""
            elif runner == "tap":
                message = message.removeprefix("error: ") if message.startswith("error: ") else ""
                if message in ("|-", "|", ">-"):
                    waiting, message = (name, "block"), ""
            if message:
                names[name] = names[name] or message
                waiting = None
                continue
        if _ERROR.search(line):
            errors.pop(line, None)
            errors[line] = None
            if len(errors) > ERRORS:
                del errors[next(iter(errors))]


def _printable(line: str) -> str:
    shown = "".join(char if char.isprintable() else " " for char in line[:SHOWN_CHARS])
    while len(json.dumps(shown)) > SHOWN_BYTES:
        shown = shown[:-10]
    return shown if len(shown) == len(line) else shown + "..."


def _short(line: str) -> str:
    return _printable(line.strip())


def _section(title: str, rows: list[str], room: int, *, newest: bool = False) -> list[str]:
    """The title and the rows that fit in ``room`` bytes of the file."""
    kept: list[str] = []
    for row in rows[:-SUMMARIES - 1:-1] if newest else rows:
        room -= len(json.dumps(row))
        if room < 0:
            break
        kept.append(row)
    more = [MORE] if len(kept) < len(rows) else []
    if newest:
        return [title, *more, *reversed(kept)] if kept else []
    return [title, *kept, *more] if kept else []


# -- read by a status of one job ----------------------------------------------

def attach(state: dict, service) -> dict:
    """``state`` with the digest of its job, from ``service``'s storage; unchanged when there is none.

    A matrix parent has children in its state and no log of its own.
    """
    if state.get("lifecycle") not in _TERMINAL or "children" in state:
        return state
    try:
        with _log_directory(service.storage, state["job_id"]) as output, _open(FILE, output) as stream:
            content = stream.read(FILE_BYTES + 1)
        text = json.loads(content) if len(content) <= FILE_BYTES else None
    except Exception:  # noqa: BLE001 - no digest: the status reads as it did before
        return state
    return {**state, FIELD: text} if isinstance(text, str) else state


def pending(state: dict) -> bool:
    """Whether a job that ended just now may still get its digest."""
    return state.get("lifecycle") in ("failed", "timed_out", "cancelled") and FIELD not in state \
        and "children" not in state


def field(state: dict) -> dict:
    """The digest of a status, from this machine or a remote, as one extra field."""
    text = state.get(FIELD)
    return {FIELD: text[:FILE_BYTES]} if text and isinstance(text, str) else {}


def status_text(state: dict) -> str:
    """The lines a plain status adds; empty without a digest."""
    text = field(state).get(FIELD)
    return f"exit code {state.get('exit_code')}\n{text}" if text else ""


if __name__ == "__main__":
    signal.alarm(DEADLINE_SECONDS)  # Also without the supervisor, should that be killed.
    write(sys.argv[1])
