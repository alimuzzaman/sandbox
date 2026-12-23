"""Enter a complete `.cli-venv` before the CLI is imported (standard library only)."""

import hashlib
import importlib.util
import os
import sys
from pathlib import Path


def enter_ready_venv(root: Path) -> None:
    """Start again in .cli-venv now when this Python lacks PyYAML.

    ``sandbox.core._config.bootstrap_cli_dependencies`` does the same once a
    command needs PyYAML, after the whole CLI has been imported; that import was
    then done twice. Only a venv it already completed is used here. A missing or
    outdated one is still built there, under its lock.
    """
    if importlib.util.find_spec("yaml") is not None:
        return
    venv = root / ".cli-venv"
    python = venv / "bin" / "python"
    try:
        if Path(sys.prefix).resolve() == venv.resolve() or not python.exists():
            return
        installed = (venv / ".requirements-cli.sha256").read_text(encoding="ascii").strip()
        if installed != hashlib.sha256((root / "requirements-cli.txt").read_bytes()).hexdigest():
            return
        os.execv(str(python), [str(python), str(root / "sb"), *sys.argv[1:]])
    except (OSError, ValueError):
        return  # the ordinary path reports or repairs it
