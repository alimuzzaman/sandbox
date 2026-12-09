"""Read this machine's ``$SANDBOX_HOME/sandbox.local.yml`` without side effects.

``load_config`` also merges the checked-in ``sandbox.yml``, can print, install
PyYAML and re-exec, and exits on errors. Settings that must fail closed, or
must never come from the checkout, read the local file here instead.
"""
from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path


class LocalConfigError(ValueError):
    """The local file exists but cannot be read as a YAML mapping."""


def read_local_config() -> Mapping | None:
    """The file as a mapping; None when it does not exist or is empty."""
    from sandbox.core._paths import CONFIG_LOCAL
    path = Path(CONFIG_LOCAL)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        if path.is_symlink():
            # A link whose target is gone (an unmounted volume) is not "no file".
            raise LocalConfigError(f"{path.name} is a link to a missing file") from None
        return None
    except (OSError, UnicodeDecodeError) as exc:
        raise LocalConfigError(f"{path.name} could not be read ({type(exc).__name__})") from None
    try:
        import yaml
    except ImportError:
        raise LocalConfigError(f"PyYAML is needed to read {path.name}") from None
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError:
        raise LocalConfigError(f"{path.name} is not valid YAML") from None
    if data is None:
        return None
    if not isinstance(data, Mapping):
        raise LocalConfigError(f"{path.name} must hold a mapping")
    return data
