"""Warn when a remote's ``sb`` runs from a release that is not ``current``.

On a remote with the release layout (``sandbox/remote_runtime/releases.py``)
``$SANDBOX_HOME/current`` names the active release and older ones stay under
``releases/<rev>`` until gc. Picking an ``sb`` by sorting release directories
ran a 10-day-old release whose admission refused every nested apply
(feedback 9cf6dfa8). Durable jobs keep the release that admitted them on
purpose, so they are never warned.
"""
from __future__ import annotations

import os
from pathlib import Path


def stale_release(root: Path, environ=os.environ) -> tuple[str, str] | None:
    """(running release, current release) when ``root`` is an older release."""
    if environ.get("SANDBOX_DURABLE_JOB_ID"):
        return None
    try:
        running = Path(root).resolve()
        releases = running.parent
        if releases.name != "releases":
            return None
        current = (releases.parent / "current").resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    if current == running or current.parent != releases:
        return None
    return running.name, current.name


def warn_if_stale_release(root: Path, stream, environ=os.environ) -> None:
    found = stale_release(root, environ)
    if found is None:
        return
    running, current = found
    home = Path(root).resolve().parent.parent
    print(f"sb: warning: this is release {running}, not the current release {current}; "
          f"run {home}/current/sb (or {home}/sb-src/sb) instead", file=stream)
