"""Rebuild the host's directory index in its own ``systemd --user`` unit.

A full walk of a large host takes about 20 minutes, longer than a panel request
or the daily cleanup's bound. A transient unit outlives both, and its fixed
name lets one scan run at a time: starting a second one fails while the first
is active. The daily cleanup and the panel's "Full rescan" both start it here.
"""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

from .host_guard import host_runtime

UNIT = "sandbox-storage-index"
SCAN_BUDGET_SECONDS = 3600
# The daily cleanup skips its scan when a complete one is younger than this, so
# a routine that runs every half hour does not walk the disk every half hour.
FRESH_SECONDS = 20 * 3600


def _run(argv: list[str], timeout: float = 15) -> tuple[int, str]:
    from sandbox.jobs.scope import _manager_environment

    environment, _added = _manager_environment()
    # Timestamps are parsed only in UTC and in the C locale.
    environment.update({"TZ": "UTC", "LC_ALL": "C"})
    try:
        completed = subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
                                   check=False, stdin=subprocess.DEVNULL, env=environment)
    except (OSError, subprocess.SubprocessError):
        return 124, ""
    return completed.returncode, completed.stdout or ""


def running() -> dict:
    """``{"running": bool, "started_at": iso | None}`` for the scan unit."""
    from .cleanup_routine.units import _systemd_utc

    idle = {"running": False, "started_at": None}
    if shutil.which("systemctl") is None:
        return idle
    code, output = _run(["systemctl", "--user", "show", f"{UNIT}.service",
                         "--property=ActiveState,ExecMainStartTimestamp"], timeout=5)
    values = dict(line.split("=", 1) for line in output.splitlines() if "=" in line)
    if code != 0 or values.get("ActiveState") not in {"active", "activating"}:
        return idle
    return {"running": True,
            "started_at": _systemd_utc(values.get("ExecMainStartTimestamp") or "")}


def start() -> str:
    """Start a scan of this host: ``started``, ``running`` or ``unavailable``."""
    if shutil.which("systemd-run") is None:
        return "unavailable"
    if running()["running"]:
        return "running"
    root = Path(__file__).resolve().parents[2]
    code, _output = _run([
        "systemd-run", "--user", "--quiet", "--collect", f"--unit={UNIT}",
        "--description=Sandbox storage scan",
        f"--property=RuntimeMaxSec={SCAN_BUDGET_SECONDS + 60}",
        "--property=Nice=10", "--property=IOSchedulingPriority=7",
        f"--working-directory={root}",
        f"--setenv=SANDBOX_HOME={host_runtime().parent}",
        f"--setenv=PATH={os.environ.get('PATH') or os.defpath}",
        "--", sys.executable, "-m", "sandbox.resources.index_refresh",
    ], timeout=10)
    if code == 0:
        return "started"
    # Another caller may have started it between the check and the launch.
    return "running" if running()["running"] else "unavailable"


def index_age(runtime: Path) -> float | None:
    """Age of the saved index in seconds; None unless every mount is complete.

    An entry for a disk that is no longer mounted is never walked again, so it
    does not count.
    """
    try:
        payload = json.loads((runtime / "resources" / "directory-index.json").read_text(
            encoding="utf-8"))
        mounts = [item for path, item in payload["mounts"].items() if os.path.ismount(path)]
        if not mounts or not all(item["complete"] is True for item in mounts):
            return None
        age = time.time() - min(float(item["created_at"]) for item in mounts)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None
    return age if math.isfinite(age) and age >= 0 else None


def start_if_due(runtime: Path) -> str:
    """The daily cleanup's call: also ``fresh``, or ``skipped_foreign_runtime``."""
    from sandbox.core._paths import RUNTIME_DIR

    # The unit scans this host's own home, so a run against a temporary root
    # (tests, tools) never starts one.
    if Path(runtime).resolve() != Path(RUNTIME_DIR).resolve():
        return "skipped_foreign_runtime"
    age = index_age(Path(runtime))
    if age is not None and age < FRESH_SECONDS:
        return "fresh"
    return start()


def main() -> int:
    """The unit's command: walk the host and save the index."""
    from .remote import LocalProbeAdapter

    payload = LocalProbeAdapter().observe_reclaim(
        budget_seconds=SCAN_BUDGET_SECONDS, directory_cache="refresh", deep=True)
    index = (payload.get("deep_attribution") or {}).get("directory_index") or {}
    print(json.dumps({key: index.get(key) for key in ("mount", "source", "complete")}))
    return 0 if index.get("complete") is True else 1


if __name__ == "__main__":
    raise SystemExit(main())
