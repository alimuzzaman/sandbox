"""The only approved captured-subprocess boundary for tests."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import shlex
import subprocess
import sys
from typing import Any

from sandbox.services.environment import (
    ExplicitEnvironment,
    compatible_subprocess_environment,
)


def synthetic_environment(
    overrides: Mapping[str, str] | None = None,
) -> ExplicitEnvironment:
    """Build a compatibility-only child environment with synthetic overrides."""
    return compatible_subprocess_environment(overrides)


def run_test_process(
    argv: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
    timeout: float = 90,
    **kwargs: Any,
) -> subprocess.CompletedProcess:
    """Run one captured test child without implicit parent-env inheritance."""
    if "shell" in kwargs or "timeout" in kwargs:
        raise TypeError("run_test_process owns shell and timeout")
    return subprocess.run(
        list(argv),
        env=synthetic_environment(env),
        timeout=timeout,
        shell=False,
        **kwargs,
    )


def python_script(source: str) -> str:
    """An executable script that runs ``source`` with this Python.

    Not ``env python3``: that can be a version-manager shim, several times
    slower to start. Not a direct shebang: the kernel splits it at a space in
    the path. To the shell the first lines are ``exec python "$0" "$@"``, to
    Python they are a string.
    """
    return f"""#!/bin/sh
'''exec' {shlex.quote(sys.executable)} "$0" "$@"
' '''
{source}"""
