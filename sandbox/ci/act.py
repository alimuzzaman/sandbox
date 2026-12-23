"""Run ``act`` so that it leaves nothing behind.

``--rm`` and the options here are act's own, not flags of a Sandbox command.
"""
from __future__ import annotations

import subprocess

# Without --rm act keeps a failed job's containers, network and volumes, and
# the next job on the same host port cannot start.
CLEANUP_OPTIONS = ("--rm",)
# How long act gets to end after it is told to stop: it still runs the job's
# post steps, then removes its containers.
STOP_SECONDS = 120


def run(cmd: list[str], *, cwd: str, timeout: int, env: dict | None) -> subprocess.CompletedProcess:
    """Run act and capture its output; ask it to stop when the time is up.

    ``subprocess.run`` kills on a timeout, and a killed act leaves its job and
    service containers, network and volumes behind. act removes them itself on
    SIGTERM, so it gets that first and is killed only if it does not end.
    """
    process = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               text=True, cwd=cwd, env=env)
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except BaseException as exc:
        process.terminate()
        try:
            stdout, stderr = process.communicate(timeout=STOP_SECONDS)
        except subprocess.TimeoutExpired:
            process.kill()
            stdout, stderr = process.communicate()
        if isinstance(exc, subprocess.TimeoutExpired):
            raise subprocess.TimeoutExpired(cmd, timeout, output=stdout, stderr=stderr) from None
        raise
    return subprocess.CompletedProcess(cmd, process.returncode, stdout, stderr)
