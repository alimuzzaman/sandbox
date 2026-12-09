"""The ``sb`` a scheduler unit runs.

launchd and systemd do not search the user's shell PATH, so a unit that runs a
bare ``sb`` never starts. Units name an absolute launcher instead.
"""
from __future__ import annotations

import os
from pathlib import Path
import posixpath
import shutil

BARE = "sb"


def scheduler_launcher() -> str | None:
    """Absolute path of the ``sb`` a scheduled unit should run; None when there is none.

    The ``sb`` found on PATH is kept unresolved, so a stable shim such as
    ``~/.local/bin/sb`` survives client updates. Without one, this checkout's
    own launcher is used.
    """
    found = shutil.which(BARE)
    if found:
        return os.path.abspath(found)
    own = Path(__file__).resolve().parents[2] / BARE
    if own.is_file() and os.access(own, os.X_OK):
        return str(own)
    return None


def is_launcher(program: object) -> bool:
    """A bare ``sb`` (older units) or a normalised absolute path to a file named ``sb``."""
    return isinstance(program, str) and (program == BARE or (
        program.startswith("/") and posixpath.normpath(program) == program
        and posixpath.basename(program) == BARE))
