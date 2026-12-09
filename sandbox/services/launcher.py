"""The ``sb`` a scheduler unit runs.

launchd never searches the user's shell PATH, and a systemd user manager has its
own, so a unit that runs a bare ``sb`` may never start. Units name an absolute
launcher instead.
"""
from __future__ import annotations

import os
from pathlib import Path
import posixpath
import re
import shutil

BARE = "sb"
# systemd expands % specifiers and splits on whitespace, so a launcher path is
# limited to characters that need no escaping in a unit file or a plist.
_PLAIN_PATH = re.compile(r"/[A-Za-z0-9._/@+-]*\Z")


def _plain(path: str) -> bool:
    return (bool(_PLAIN_PATH.fullmatch(path)) and posixpath.normpath(path) == path
            and posixpath.basename(path) == BARE)


def scheduler_launcher() -> str | None:
    """Absolute path of the ``sb`` a scheduled unit should run; None when there is none.

    The ``sb`` found on PATH (absolute PATH entries only) is kept unresolved, so
    a stable shim such as ``~/.local/bin/sb`` survives client updates. Without
    one, this checkout's own launcher is used. A path with characters a unit
    file would reinterpret is never returned.
    """
    absolute = os.pathsep.join(entry for entry in os.environ.get("PATH", "").split(os.pathsep)
                               if os.path.isabs(entry))
    found = shutil.which(BARE, path=absolute) if absolute else None
    if found and _plain(os.path.normpath(found)):
        return os.path.normpath(found)
    own = str(Path(__file__).resolve().parents[2] / BARE)
    if _plain(own) and os.path.isfile(own) and os.access(own, os.X_OK):
        return own
    return None


def is_launcher(program: object) -> bool:
    """A bare ``sb`` (older units) or a plain normalised absolute path to a file named ``sb``."""
    return isinstance(program, str) and (program == BARE or _plain(program))
