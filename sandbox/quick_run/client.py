"""The Mac side of `sb run`: one SSH connection to ``runner.py``, and again when that breaks."""
from __future__ import annotations

import errno
import gzip
import json
import os
import select
import shlex
import signal
import stat
import subprocess
import tempfile
import time
import zlib
from pathlib import Path
from typing import BinaryIO, Callable, Iterator

import sandbox.core._remote as remote_core
from sandbox.services.redaction import StreamingRedactor, redact_text

from .source import Tree, open_inside

RUNNER = Path(__file__).with_name("runner.py")
# Reads the runner and starts it; everything else travels as data on stdin.
BOOTSTRAP = ("import sys,zlib;i=sys.stdin.buffer;SOURCE=zlib.decompress(i.read(int(i.readline()))).decode();"
             "exec(compile(SOURCE,'sb-run','exec'))")
CONNECT_SECONDS = 45
SILENT_SECONDS = 45  # The runner says something every 10 seconds.
STUCK_SECONDS = 120  # As long as the runner waits for the next bytes of an upload.
RETRY_SECONDS = 600
_RETRY_DELAYS = (0, 2, 5, 10, 20, 30)
PROGRESS_SECONDS = 10


class RunError(RuntimeError):
    """A message for the user."""


class ConnectionLost(RunError):
    pass


class SubmissionFailed(RunError):
    """The upload could not have started a run."""


class AcceptanceUnknown(ConnectionLost):
    """The last bytes may have reached the server, which has not confirmed the run."""


class WaitOver(Exception):
    """The caller's ``--max-wait`` has passed."""

    ended = False  # The run has ended; only its output did not arrive in time.


class Interrupted(BaseException):
    """Ctrl-C or a SIGTERM from the caller's shell."""

    may_start = False


def remaining(until: float | None, seconds: float) -> float:
    if until is None:
        return seconds
    left = until - time.monotonic()
    if left <= 0:
        raise WaitOver()
    return min(seconds, left)


class Channel:
    """One call of the runner."""

    def __init__(self, target: dict, request: dict, until: float | None = None) -> None:
        self.buffer, self.until = b"", until  # ``until`` is when the caller stops waiting.
        self.sent = False  # The upload's final frame may have reached the server.
        with remote_core._ssh_session(target, may_open=False) as connection:
            argv = remote_core.ssh_command_args(target, "python3 -I -c " + shlex.quote(BOOTSTRAP), **connection)
        self.errors = tempfile.TemporaryFile()
        try:
            # In a session of its own, so that Ctrl-C reaches this process only.
            self.process = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.errors,
                                            start_new_session=True)
        except BaseException:
            self.errors.close()
            raise
        try:
            os.set_blocking(self.process.stdin.fileno(), False)
            source = zlib.compress(RUNNER.read_bytes())
            self.write(b"%d\n" % len(source) + source)
            if request:
                self.ask(request)
        except BaseException:
            self.close()
            raise

    def ask(self, request: dict) -> None:
        body = gzip.compress(json.dumps(request).encode(), 1)
        self.write(b"%d\n" % len(body) + body)

    def _limit(self, seconds: float) -> float:
        """How long to wait now: ``seconds``, or less when the caller stops before."""
        return remaining(self.until, seconds)

    def write(self, data: bytes) -> int:
        rest, stuck = memoryview(data), time.monotonic() + STUCK_SECONDS
        try:
            while rest:
                if select.select([], [self.process.stdin], [], self._limit(max(0, stuck - time.monotonic())))[1]:
                    try:
                        rest = rest[os.write(self.process.stdin.fileno(), rest):]
                        stuck = time.monotonic() + STUCK_SECONDS
                    except BlockingIOError:  # Some room, but less than one write takes.
                        time.sleep(.01)
                elif time.monotonic() >= stuck:
                    raise ConnectionLost("the remote takes no more data")
        except (BrokenPipeError, ValueError):
            raise ConnectionLost(self.reason()) from None
        return len(data)

    def _fill(self, deadline: float) -> None:
        while not select.select([self.process.stdout], [], [], self._limit(max(0, deadline - time.monotonic())))[0]:
            if time.monotonic() >= deadline:
                raise ConnectionLost("the remote does not answer")
        chunk = os.read(self.process.stdout.fileno(), 1 << 18)
        if not chunk:
            raise ConnectionLost(self.reason())
        self.buffer += chunk

    def event(self, silent: float = SILENT_SECONDS) -> dict:
        """The next message."""
        deadline = time.monotonic() + silent
        while b"\n" not in self.buffer:
            self._fill(deadline)
        line, _, self.buffer = self.buffer.partition(b"\n")
        try:
            message = json.loads(line)
        except ValueError:
            raise ConnectionLost("the remote sent an invalid sb run reply: "
                                 + redact_text(line[:200].decode("utf-8", "replace"))) from None
        if not isinstance(message, dict) or not isinstance(message.get("event"), str):
            raise ConnectionLost("the remote sent an invalid sb run reply")
        if message["event"] == "refused":
            raise RunError(redact_text(message["message"]))
        return message

    def read(self, size: int = -1) -> bytes:  # For gzip.
        if not self.buffer:
            self._fill(time.monotonic() + SILENT_SECONDS)
        size = len(self.buffer) if size < 0 else size
        data, self.buffer = self.buffer[:size], self.buffer[size:]
        return data

    def reason(self) -> str:
        """The last lines of ssh or the runner."""
        try:
            self.process.wait(self._limit(1))
        except subprocess.TimeoutExpired:
            return "the connection closed"
        self.errors.seek(max(0, self.errors.seek(0, os.SEEK_END) - 4000))
        lines = self.errors.read(4000).decode("utf-8", "replace").strip().splitlines()
        text = remote_core.redact_ssh_connection(" | ".join(lines[-3:]))
        return redact_text(text) or f"the connection closed (exit {self.process.returncode})"

    def close(self) -> None:
        if self.process.poll() is None:
            self.process.terminate()
        for stream in (self.process.stdin, self.process.stdout, self.errors):
            try:
                stream.close()
            except OSError:
                pass

    def __enter__(self) -> "Channel":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()


def upload(channel: Channel, trees: list[Tree], wanted: list[list[str]],
           progress: Callable[[str], None] = lambda _text: None) -> tuple[int, int]:
    """Send the files the remote asked for, as they are now; (how many, bytes on the wire)."""
    compressor = zlib.compressobj(level=1, wbits=31)  # gzip, with no writes during unwinding
    total, count, size = sum(map(len, wanted)), 0, 0
    next_report = time.monotonic() + PROGRESS_SECONDS
    progress(f"uploading {total} changed files")

    def send(data: bytes) -> None:
        nonlocal size, next_report
        channel._limit(STUCK_SECONDS)
        size += channel.write(compressor.compress(data))
        if time.monotonic() >= next_report:
            progress(f"uploading changed files: {count}/{total} ({size // 1024} KB sent)")
            next_report = time.monotonic() + PROGRESS_SECONDS

    def head(**fields) -> None:
        send(json.dumps(fields).encode() + b"\n")

    if len(trees) != len(wanted):
        raise RunError("the remote asked for the wrong number of folders")
    for number, (tree, paths) in enumerate(zip(trees, wanted)):
        for path in paths:
            if tree.files.get(path, ("",))[0] != "file":
                raise RunError("the remote asked for a file that is not in the list")
            channel._limit(STUCK_SECONDS)
            try:
                handle = open_inside(tree.root, path)
            except (FileNotFoundError, NotADirectoryError):
                head(tree=number, path=path, gone=True)
            except OSError as error:
                if error.errno != errno.ELOOP:
                    raise
                head(tree=number, path=path, gone=True)
            else:
                with open(handle, "rb") as source:
                    info = os.fstat(handle)
                    if not stat.S_ISREG(info.st_mode):
                        head(tree=number, path=path, gone=True)
                    else:
                        head(tree=number, path=path, size=info.st_size, mtime=info.st_mtime_ns,
                             ctime=info.st_ctime_ns, inode=info.st_ino, executable=bool(info.st_mode & 0o100))
                        for chunk in _chunks(source, info.st_size):
                            send(chunk)
                        after = os.fstat(handle)
                        if (after.st_size, after.st_mtime_ns, after.st_ctime_ns) != (
                                info.st_size, info.st_mtime_ns, info.st_ctime_ns):
                            raise RunError(f"{path!r} changed while it was being sent")
            count += 1
    # Only the final write includes the end marker and gzip trailer. Silence after it is ambiguous.
    final = compressor.compress(b'{"end": true}\n') + compressor.flush()
    channel._limit(STUCK_SECONDS)
    channel.sent = True
    size += channel.write(final)
    channel.process.stdin.close()
    return count, size


def start(target: dict, request: dict, read_trees: Callable[[], list[tuple[Tree, dict]]],
          told: Callable[[int, int, list[Tree]], None], until: float | None = None,
          progress: Callable[[str], None] = lambda _text: None) -> Channel | None:
    """Send the files and the request. The connection opens while the file list is read.

    None when the last bytes may have arrived: look up the same ID on a new connection."""
    channel = None
    phase = "connecting and listing files"
    try:
        progress(phase)
        channel = Channel(target, {}, until)
        trees = read_trees()
        phase = "sending the file list"
        progress(phase)
        channel.ask({**request, "op": "start",
                     "trees": [{**about, "name": tree.name, "files": tree.files} for tree, about in trees]})
        message = channel.event(silent=CONNECT_SECONDS)
        while message["event"] != "want":
            if message["event"] == "tree_lock":
                phase = "waiting for the source lock for " + message["tree"]
                progress(phase)
            message = channel.event()
        phase = "uploading changed files"
        sent = [tree for tree, _ in trees]
        told(*upload(channel, sent, message["files"], progress), sent)
        return channel
    except BaseException as error:
        if channel is not None:
            channel.close()
        if channel is not None and channel.sent:
            if isinstance(error, Interrupted):
                error.may_start = True
            if isinstance(error, (ConnectionLost, WaitOver, OSError)):
                return None
            raise
        if isinstance(error, WaitOver):
            raise SubmissionFailed(f"reached --max-wait while {phase}; nothing ran") from None
        if isinstance(error, (RunError, OSError, EOFError)):
            raise SubmissionFailed(f"{phase}: {error}; nothing ran") from None
        raise


def follow(target: dict, run_id: str, channel: Channel | None = None, *, started: bool = False,
           until: float | None = None, folder: Path, on_state: Callable[[dict], None]) -> dict:
    """Wait for the end of the run, over a new connection each time one breaks; the final state."""
    broken_since, attempt, last = None, 0, None
    reached = started  # A remote that never answered is an error, not a break.
    while True:
        reconnect_by = None if broken_since is None else broken_since + RETRY_SECONDS
        try:
            if channel is None:
                delay = _RETRY_DELAYS[min(attempt, len(_RETRY_DELAYS) - 1)]
                if until is not None and time.monotonic() + delay >= until:
                    raise WaitOver()
                if reconnect_by is not None and time.monotonic() + delay >= reconnect_by:
                    raise ConnectionLost("could not reconnect to the remote")
                time.sleep(delay)
                attempt += 1
                deadline = min(until, reconnect_by) if until is not None and reconnect_by is not None else (
                    reconnect_by if until is None else until)
                channel = Channel(target, {"op": "wait", "id": run_id}, deadline)
            while True:
                message = channel.event()
                reached = True
                if message["event"] == "unknown":
                    if started:
                        raise AcceptanceUnknown("the remote has no submission record yet")
                    raise RunError(f"there is no submission record for run {run_id} on the remote")
                if message["event"] == "tick" or message["event"] == "state" and message["state"] != last:
                    broken_since, attempt = None, 0  # News, or a connection that held; a greeting is neither.
                    reconnect_by = None
                    channel.until = until
                if message["event"] == "state":
                    last = message["state"]
                    on_state(last)
                elif message["event"] == "output":
                    try:
                        receive(channel, folder)
                    except WaitOver as over:
                        over.ended = True
                        raise
                    except OSError as error:
                        if error.errno is None:  # Damaged on the way.
                            raise
                        raise RunError(f"run {run_id} has ended, but its output could not be written here: {error}. "
                                       "Fetch it again with --wait") from None
                    return message["state"]
        except AcceptanceUnknown:
            raise
        except WaitOver:
            if reconnect_by is not None and (until is None or reconnect_by < until) \
                    and time.monotonic() >= reconnect_by:
                raise ConnectionLost(f"no connection to the remote for {RETRY_SECONDS // 60} minutes") from None
            raise
        except (ConnectionLost, EOFError, OSError, zlib.error) as error:
            if not reached:
                raise RunError(f"could not reach the remote: {error}") from None
            broken_since = time.monotonic() if broken_since is None else broken_since
            if time.monotonic() - broken_since + _RETRY_DELAYS[min(attempt, len(_RETRY_DELAYS) - 1)] >= RETRY_SECONDS:
                raise ConnectionLost(
                    f"no connection to the remote for {RETRY_SECONDS // 60} minutes: {error}") from None
        finally:
            if channel is not None:
                channel.close()
                channel = None


def receive(channel: Channel, folder: Path) -> None:
    """Write the logs (redacted) and the requested files into the run's local folder."""
    with gzip.GzipFile(fileobj=channel, mode="rb") as stream:
        while True:
            head = json.loads(stream.readline() or b"null")
            if head is None:
                raise EOFError("the output is cut")
            if head["kind"] == "end":
                return
            path = _place(folder, ("files/" if head["kind"] == "file" else "") + head["name"])
            handle, partial = tempfile.mkstemp(dir=_place(folder, ".partial/x").parent)
            try:
                with open(handle, "wb") as target:
                    if head["kind"] == "log":
                        _redacted(stream, head["size"], target)
                    else:
                        for chunk in _chunks(stream, head["size"]):
                            target.write(chunk)
                os.chmod(partial, 0o755 if head["executable"] else 0o644)
                os.replace(partial, path)
            finally:
                Path(partial).unlink(missing_ok=True)


def _place(folder: Path, name: str) -> Path:
    """Where the file ``name`` goes, with its folders made; none of them may be a link."""
    parts = name.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise RunError("the remote sent an unsafe file name")
    for part in ("", *parts[:-1]):
        folder = folder / part
        if folder.is_symlink():
            raise RunError(f"{folder} is a link; sb run writes nothing through it")
        folder.mkdir(exist_ok=True)
    return folder / parts[-1]


def _chunks(stream: BinaryIO, size: int) -> Iterator[bytes]:
    while size:
        chunk = stream.read(min(size, 1 << 18))
        if not chunk:
            raise EOFError("the output is cut")
        size -= len(chunk)
        yield chunk


def _redacted(stream: BinaryIO, size: int, target: BinaryIO) -> None:
    from .report import plain
    redactor, rest = StreamingRedactor(), b""
    for chunk in _chunks(stream, size):
        rest += chunk
        whole, newline, rest = rest.rpartition(b"\n")
        target.write(redactor.feed(plain(whole + newline)))
    target.write(redactor.feed(plain(rest), final=True))


def catch_termination() -> None:
    """A shell that ends this command gets the same answer as Ctrl-C."""
    def leave(_signal, _frame):
        raise Interrupted()
    for name in (signal.SIGINT, signal.SIGTERM):
        signal.signal(name, leave)
