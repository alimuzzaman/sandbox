"""One private SSH connection for the commands of one ``sb`` process.

A joined remote is reached through Tailscale SSH, which decides at connection
time who may log in. Sandbox therefore never shares a connection between
invocations. Inside one invocation each new connection only repeats the same
decision, at about 1.6 seconds a time, so the first command keeps its connection
open and the later ones use it.

- The socket is in a new 0700 directory with a random name that only this
  process knows. Another ``sb`` never looks for it, and a forked child forgets it.
- It is not used for new commands after ``MAX_AGE_SECONDS``: the next one
  connects again and the policy is evaluated again. Sleep counts.
- It closes when the process exits. After a kill it ends by itself once it has
  been idle for ``IDLE_SECONDS``.
- A command goes to the open connection only after its master has answered.
  Otherwise the command opens a new one, and the old one gets no more commands.
- A command is never sent twice. ``ssh`` alone would connect again when its
  master fails while it takes the command, so a command on the open connection may
  not connect (``ProxyCommand=false``).
"""
from __future__ import annotations

import atexit
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator, NamedTuple

MAX_AGE_SECONDS = 120
IDLE_SECONDS = 40
# Stop using an idle connection well before it can end between check and use.
REUSE_IDLE_SECONDS = 30
# sshd allows 10 sessions on a connection by default; more commands connect alone.
MAX_SESSIONS = 8
ANSWER_SECONDS = 2
_PREFIX = "p-"
_LEFTOVER_SECONDS = 3600


class Control(NamedTuple):
    path: str
    opens: bool

    def options(self) -> list[str]:
        """What replaces the options of a command that connects alone."""
        if self.opens:
            return ["-o", "ProxyCommand=none", "-o", "ControlMaster=auto",
                    "-o", f"ControlPersist={IDLE_SECONDS}", "-o", f"ControlPath={self.path}"]
        return ["-o", "ProxyCommand=false", "-o", "ControlMaster=no", "-o", f"ControlPath={self.path}"]


@dataclass
class _Connection:
    path: str
    target: str
    born: float = field(default_factory=time.monotonic)
    # The monotonic clock of macOS stands still while the machine sleeps.
    born_wall: float = field(default_factory=time.time)
    ended: float = 0.0
    ended_wall: float = 0.0
    opening: bool = True
    answered: bool = True
    active: int = 1

    def fresh(self) -> bool:
        if _elapsed(self.born, self.born_wall) >= MAX_AGE_SECONDS:
            return False
        return self.active > 0 or _elapsed(self.ended, self.ended_wall) < REUSE_IDLE_SECONDS

    def answers(self, deadline: float | None) -> bool:
        """The master itself replies; an accepted socket alone proves nothing."""
        return self._ask("check", deadline)

    def close(self, deadline: float | None) -> None:
        if self.answered:  # Else its master ends by itself when idle.
            self._ask("exit", deadline)
        shutil.rmtree(os.path.dirname(self.path), ignore_errors=True)

    def _ask(self, request: str, deadline: float | None) -> bool:
        if not os.path.lexists(self.path):
            return False
        timeout = ANSWER_SECONDS if deadline is None else min(ANSWER_SECONDS, deadline - time.monotonic())
        if timeout <= 0:
            return False
        with suppress(OSError, subprocess.SubprocessError):
            return subprocess.run(
                ["ssh", "-F", "/dev/null", "-o", f"ControlPath={self.path}", "-O", request, self.target],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=timeout, check=False).returncode == 0
        return False


_lock = threading.Lock()
_current: dict[str, _Connection] = {}
_retired: list[_Connection] = []


def _elapsed(monotonic: float, wall: float) -> float:
    return max(time.monotonic() - monotonic, abs(time.time() - wall))


@contextmanager
def lease(root: Path, target: str, *, may_open: bool = True,
          deadline: float | None = None) -> Iterator[Control | None]:
    """How one command to ``target`` connects; None: alone, as without this module."""
    if deadline is not None and not _lock.acquire(timeout=max(0, deadline - time.monotonic())):
        yield None
        return
    if deadline is None:
        _lock.acquire()
    try:
        connection, control = _take(root, target, may_open, deadline)
    finally:
        _lock.release()
    try:
        yield control
    finally:
        if connection is not None:
            with _lock:
                connection.active -= 1
                connection.ended, connection.ended_wall = time.monotonic(), time.time()
                if control.opens:
                    connection.opening = False
                _close_unused(_retired, deadline)


def _take(root: Path, target: str, may_open: bool,
          deadline: float | None) -> tuple[_Connection | None, Control | None]:
    if deadline is not None and time.monotonic() >= deadline:
        return None, None
    connection = _current.get(target)
    if connection is not None and connection.fresh():
        answered = connection.answers(deadline)
        if deadline is not None and time.monotonic() >= deadline:
            return None, None  # A short caller budget does not invalidate a master.
        if answered:
            if connection.active >= MAX_SESSIONS:
                return None, None
            connection.active += 1
            return connection, Control(connection.path, opens=False)
        if connection.opening:
            return None, None  # Another thread is logging in just now.
        connection.answered = False
    if connection is not None:
        del _current[target]
        _retired.append(connection)
    _close_unused(_retired, deadline)
    path = _new_path(root) if may_open and (deadline is None or time.monotonic() < deadline) else None
    if path is None:
        return None, None
    _current[target] = connection = _Connection(path, target)
    return connection, Control(path, opens=True)


def _new_path(root: Path) -> str | None:
    """A socket path that is proven to work, in a directory of its own; else None."""
    directory = None
    try:
        info = os.lstat(root)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            return None
        _remove_leftovers(root)
        directory = tempfile.mkdtemp(prefix=_PREFIX, dir=root)
        path = directory + "/m"
        # OpenSSH first binds the path with a dot and 16 characters added. It
        # also expands % and ${} and splits at spaces.
        limit = 108 if sys.platform.startswith("linux") else 104
        if len(os.fsencode(path)) + 17 + 1 > limit or not re.fullmatch(r"[A-Za-z0-9._/@+-]+", path):
            raise OSError("no usable socket path")
        with socket.socket(socket.AF_UNIX) as trial:
            trial.bind(path)
        os.unlink(path)
        return path
    except OSError:
        if directory is not None:
            shutil.rmtree(directory, ignore_errors=True)
        return None


def _remove_leftovers(root: Path) -> None:
    """Directories of killed processes; no connection is used for this long."""
    for entry in os.scandir(root):
        if entry.name.startswith(_PREFIX) and entry.is_dir(follow_symlinks=False) \
                and time.time() - entry.stat(follow_symlinks=False).st_mtime > _LEFTOVER_SECONDS:
            shutil.rmtree(entry.path, ignore_errors=True)


def _close_unused(connections: list[_Connection], deadline: float | None = None) -> None:
    """One with a lease keeps its socket: that command may not have connected yet."""
    for connection in [item for item in connections if item.active == 0]:
        connections.remove(connection)
        connection.close(deadline)


def close() -> None:
    with _lock:
        _retired.extend(_current.values())
        _current.clear()
        _close_unused(_retired)


def _forget() -> None:
    global _lock
    _lock = threading.Lock()
    _current.clear()
    _retired.clear()


atexit.register(close)
os.register_at_fork(after_in_child=_forget)
