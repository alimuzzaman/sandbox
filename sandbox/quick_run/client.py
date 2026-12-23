"""The Mac side of `sb run`: one SSH connection to ``runner.py``, and again when that breaks."""
from __future__ import annotations

import gzip
import json
import os
import select
import shlex
import signal
import subprocess
import tempfile
import time
import zlib
from pathlib import Path
from typing import BinaryIO, Callable, Iterator

import sandbox.core._remote as remote_core
from sandbox.services.redaction import StreamingRedactor, redact_text

from .source import Tree

RUNNER = Path(__file__).with_name("runner.py")
# Reads the runner and starts it; everything else travels as data on stdin.
BOOTSTRAP = ("import sys,zlib;i=sys.stdin.buffer;SOURCE=zlib.decompress(i.read(int(i.readline()))).decode();"
             "exec(compile(SOURCE,'sb-run','exec'))")
CONNECT_SECONDS = 45
SILENT_SECONDS = 45  # The runner says something every 10 seconds.
RETRY_SECONDS = 600
_RETRY_DELAYS = (0, 2, 5, 10, 20, 30)


class RunError(RuntimeError):
    """A message for the user."""


class ConnectionLost(RunError):
    pass


class WaitOver(Exception):
    """The caller's ``--max-wait`` has passed."""


class Interrupted(BaseException):
    """Ctrl-C or a SIGTERM from the caller's shell."""


class Channel:
    """One call of the runner."""

    def __init__(self, target: dict, request: dict) -> None:
        self.buffer = b""
        self.errors = tempfile.TemporaryFile()
        with remote_core._ssh_session(target, may_open=False) as connection:
            argv = remote_core.ssh_command_args(target, "python3 -I -c " + shlex.quote(BOOTSTRAP), **connection)
        # In a session of its own, so that Ctrl-C reaches this process only.
        self.process = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.errors,
                                        start_new_session=True)
        source = zlib.compress(RUNNER.read_bytes())
        self.write(b"%d\n" % len(source) + source)
        if request:
            self.ask(request)

    def ask(self, request: dict) -> None:
        body = gzip.compress(json.dumps(request).encode(), 1)
        self.write(b"%d\n" % len(body) + body)

    def write(self, data: bytes) -> int:
        try:
            self.process.stdin.write(data)
            self.process.stdin.flush()
        except (BrokenPipeError, ValueError):
            raise ConnectionLost(self.reason()) from None
        return len(data)

    def _fill(self, deadline: float) -> None:
        ready = select.select([self.process.stdout], [], [], max(0, deadline - time.monotonic()))[0]
        chunk = os.read(self.process.stdout.fileno(), 1 << 18) if ready else b""
        if not chunk:
            raise ConnectionLost(self.reason() if ready else "the remote does not answer")
        self.buffer += chunk

    def event(self, until: float | None = None, silent: float = SILENT_SECONDS) -> dict:
        """The next message; ``until`` is when the caller stops waiting."""
        deadline = time.monotonic() + silent
        while b"\n" not in self.buffer:
            if until is not None and time.monotonic() >= until:
                raise WaitOver()
            try:
                self._fill(min(deadline, until or deadline))
            except ConnectionLost:
                if self.process.poll() is None and until is not None and time.monotonic() >= until:
                    raise WaitOver() from None
                raise
        line, _, self.buffer = self.buffer.partition(b"\n")
        try:
            message = json.loads(line)
        except ValueError:
            raise RunError("the remote sent something that is not from sb run: "
                           + redact_text(line[:200].decode("utf-8", "replace"))) from None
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
            self.process.wait(5)
        except subprocess.TimeoutExpired:
            return "the connection closed"
        self.errors.seek(0)
        lines = self.errors.read()[-4000:].decode("utf-8", "replace").strip().splitlines()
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


class _Sink:
    """Counts what goes to the wire."""

    def __init__(self, channel: Channel) -> None:
        self.channel, self.size = channel, 0

    def write(self, data: bytes) -> int:
        self.size += len(data)
        return self.channel.write(bytes(data))

    def flush(self) -> None:
        pass


def upload(channel: Channel, trees: list[Tree], wanted: list[list[str]]) -> tuple[int, int]:
    """Send the files the remote asked for, as they are now; (how many, bytes on the wire)."""
    sink = _Sink(channel)
    with gzip.GzipFile(fileobj=sink, mode="wb", compresslevel=1) as stream:
        def head(**fields) -> None:
            stream.write(json.dumps(fields).encode() + b"\n")
        for number, (tree, paths) in enumerate(zip(trees, wanted)):
            for path in paths:
                try:
                    handle = os.open(tree.root / path, os.O_RDONLY | os.O_NOFOLLOW)
                except OSError:
                    head(tree=number, path=path, gone=True)
                    continue
                with open(handle, "rb") as source:
                    info = os.fstat(handle)
                    data = source.read()
                head(tree=number, path=path, size=len(data), mtime=info.st_mtime_ns,
                     executable=bool(info.st_mode & 0o100))
                stream.write(data)
        head(end=True)
    return sum(map(len, wanted)), sink.size


def start(target: dict, request: dict, read_trees: Callable[[], list[tuple[Tree, dict]]],
          told: Callable[[int, int, list[Tree]], None]) -> Channel:
    """Send the files and the request. The connection opens while the file list is read."""
    channel = Channel(target, {})
    try:
        trees = read_trees()
        channel.ask({**request, "op": "start",
                     "trees": [{**about, "name": tree.name, "files": tree.files} for tree, about in trees]})
        message = channel.event(silent=CONNECT_SECONDS)
        while message["event"] != "want":  # Another run of the same folder may be sending its files.
            message = channel.event(silent=RETRY_SECONDS)
        try:
            told(*upload(channel, [tree for tree, _ in trees], message["files"]), [tree for tree, _ in trees])
        except ConnectionLost:
            channel.event(silent=2)  # The remote's own reason, when it gave one.
            raise
        return channel
    except BaseException:
        channel.close()
        raise


def follow(target: dict, run_id: str, channel: Channel | None = None, *, max_wait: float | None, folder: Path,
           on_state: Callable[[dict], None]) -> dict:
    """Wait for the end of the run, over a new connection each time one breaks; the final state."""
    until = None if max_wait is None else time.monotonic() + max_wait
    broken_since, attempt = None, 0
    reached = channel is not None  # A remote that never answered is an error, not a break.
    while True:
        try:
            if channel is None:
                delay = _RETRY_DELAYS[min(attempt, len(_RETRY_DELAYS) - 1)]
                if until is not None and time.monotonic() + delay >= until:
                    raise WaitOver()
                time.sleep(delay)
                attempt += 1
                channel = Channel(target, {"op": "wait", "id": run_id})
            while True:
                message = channel.event(until)
                if message["event"] == "unknown":
                    raise RunError(f"there is no run {run_id} on the remote; nothing ran, or it is older than 3 days")
                broken_since, attempt, reached = None, 0, True
                if message["event"] == "state":
                    on_state(message["state"])
                elif message["event"] == "output":
                    receive(channel, folder)
                    return message["state"]
        except (ConnectionLost, EOFError, OSError, zlib.error) as error:
            if not reached:
                raise RunError(f"could not reach the remote: {error}") from None
            broken_since = broken_since or time.monotonic()
            if time.monotonic() - broken_since > RETRY_SECONDS:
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
            path = _inside(folder / ("files" if head["kind"] == "file" else ""), head["name"])
            path.parent.mkdir(parents=True, exist_ok=True)
            partial = path.with_name(path.name + ".partial")
            with open(partial, "wb") as target:
                if head["kind"] == "log":
                    _redacted(stream, head["size"], target)
                else:
                    for chunk in _chunks(stream, head["size"]):
                        target.write(chunk)
            if head["executable"]:
                partial.chmod(0o755)
            os.replace(partial, path)


def _inside(folder: Path, name: str) -> Path:
    if name.startswith("/") or any(part in ("", ".", "..") for part in name.split("/")):
        raise RunError("the remote sent an unsafe file name")
    return folder / name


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
