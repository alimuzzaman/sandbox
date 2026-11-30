"""The gate in front of a WordPress exec job's Compose create.

Run as ``python -I exec_gate.py MARKER ARGV...`` with the gate pipe as its
standard input. It waits for one line, "go"; on anything else (or end of
file) it exits 125 and runs nothing. On "go" it creates MARKER and makes it
durable (the file, then its directory, are synced) before it replaces itself
with ARGV, so after a crash a missing marker still means ARGV never ran. If
the marker cannot be made durable it runs nothing. An empty MARKER skips the
marker (used where no job records one).

Standard library only: it runs isolated (``-I``), outside the package.
"""
from __future__ import annotations

import os
import sys

REFUSED = 125


def _durable(marker: str) -> None:
    descriptor = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    directory = os.open(os.path.dirname(marker) or ".", os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def run(marker: str, argv: list, stdin: int = 0) -> int:
    """Wait for "go" on ``stdin``, make ``marker`` durable, then exec ``argv``; returns only on refusal."""
    if not argv:
        return REFUSED
    line = b""
    try:
        while not line.endswith(b"\n") and len(line) < 8:
            chunk = os.read(stdin, 1)
            if not chunk:
                break
            line += chunk
    except OSError:
        return REFUSED
    if line != b"go\n":
        return REFUSED
    try:
        if marker:
            _durable(marker)
        null = os.open(os.devnull, os.O_RDONLY)
        os.dup2(null, stdin)
        os.close(null)
        os.execvp(argv[0], argv)
    except OSError:
        return REFUSED
    return REFUSED  # pragma: no cover - execvp does not return


if __name__ == "__main__":
    if len(sys.argv) < 3:
        os._exit(REFUSED)
    os._exit(run(sys.argv[1], sys.argv[2:]))
