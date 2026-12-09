"""Operation-boundary dispatch helpers for Sandbox's owned-native RexEnv runtime.

Used by legacy CLI/core entry points (`wpcli`, `snapshot`, `restore`, `reset`,
`logs`, `ensure`) so an `owned_native` instance routes directly to
`sandbox.runtimes.rexenv` without entering Docker/Compose code paths.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
import subprocess
import types as _types
from typing import Any

from .binding import RexEnvBinding
from .client import RexClient, RexError
from . import data as rex_data
from . import execution as rex_execution

RUNTIME_FLAG_VALUES = ("docker", "rexenv")


def runtime_override_from_flag(flag: str | None) -> dict[str, Any] | None:
    """Translate ``--runtime docker|rexenv`` into a normalized wordpressRuntime dict."""
    if flag is None:
        return None
    normalized = str(flag).strip().lower()
    if normalized == "docker":
        return {"mode": "compose", "adapter": "compose", "explicit": True, "source": "cli"}
    if normalized == "rexenv":
        return {"mode": "owned_native", "adapter": "rexenv", "explicit": True, "source": "cli"}
    raise ValueError(f"unsupported --runtime value {flag!r}; expected 'docker' or 'rexenv'")


def _registry_entry_for_instance(instance: str) -> dict[str, Any] | None:
    try:
        from sandbox.core import _core
        entry = _core().registry_find_instance(instance)
    except (OSError, ValueError, RuntimeError):
        return None
    return dict(entry) if isinstance(entry, Mapping) else None


def is_rexenv_instance(instance: str) -> bool:
    """Return True when the registered instance uses the owned-native RexEnv runtime."""
    entry = _registry_entry_for_instance(instance)
    if not isinstance(entry, Mapping):
        return False
    runtime = entry.get("wordpress_runtime")
    return isinstance(runtime, Mapping) and runtime.get("mode") == "owned_native"


def rexenv_binding_for_instance(instance: str) -> dict[str, Any]:
    """Read the RexEnv binding dictionary stored for ``instance`` or fail closed."""
    entry = _registry_entry_for_instance(instance) or {}
    binding = entry.get("rexenv")
    if not isinstance(binding, Mapping):
        raise rex_data.DataError(
            "rexenv_binding_missing",
            f"instance '{instance}' has no recorded RexEnv binding",
        )
    return dict(binding)


def _wp_dir_for_instance(instance: str) -> Path:
    """The docroot RexEnv recorded for the instance's site."""
    docroot = rexenv_binding_for_instance(instance).get("docroot")
    if not isinstance(docroot, str) or not docroot:
        raise rex_data.DataError(
            "rexenv_docroot_missing",
            f"instance '{instance}' has no recorded RexEnv docroot; run ensure to finish it",
        )
    return Path(docroot)


def run_rexenv_wpcli(instance: str, args: list[str], *, check: bool = True,
                     capture: bool = False, timeout: float | None = None,
                     client: RexClient | None = None,
                     binding: Mapping[str, Any] | None = None,
                     wp_dir_path: Path | None = None):
    """Run WP-CLI inside the RexEnv instance namespace and return a CompletedProcess-like object."""
    raw_binding = dict(binding) if isinstance(binding, Mapping) else rexenv_binding_for_instance(instance)
    bound = RexEnvBinding.from_dict(raw_binding)
    target_wp = wp_dir_path if wp_dir_path is not None else _wp_dir_for_instance(instance)
    cli_client = client or RexClient()
    bounded = max(1, int(timeout if timeout is not None else 300))
    result = rex_execution.wp_cli(
        cli_client,
        bound,
        str(target_wp),
        list(args),
        key=f"wpcli-{instance}",
        timeout=bounded,
    )
    if not capture:
        import sys
        if result.stdout:
            sys.stdout.write(result.stdout)
            sys.stdout.flush()
        if result.stderr:
            sys.stderr.write(result.stderr)
            sys.stderr.flush()
    if check and result.returncode != 0:
        raise subprocess.CalledProcessError(
            result.returncode,
            ["wp", *args],
            output=result.stdout,
            stderr=result.stderr,
        )
    return _types.SimpleNamespace(
        returncode=result.returncode,
        stdout=result.stdout,
        stderr=result.stderr,
        rexenv=True,
        unit=result.unit,
    )


def rexenv_snapshot(instance: str, snap_root: Path, name: str, *, db_only: bool = False,
                    client: RexClient | None = None,
                    binding: Mapping[str, Any] | None = None,
                    wp_dir_path: Path | None = None) -> dict[str, Any]:
    raw_binding = dict(binding) if isinstance(binding, Mapping) else rexenv_binding_for_instance(instance)
    target_wp = wp_dir_path if wp_dir_path is not None else _wp_dir_for_instance(instance)
    return rex_data.snapshot(
        client or RexClient(),
        raw_binding,
        target_wp,
        Path(snap_root),
        name,
        db_only=db_only,
    )


def rexenv_restore(instance: str, snap_root: Path, name: str, *,
                   client: RexClient | None = None,
                   binding: Mapping[str, Any] | None = None,
                   wp_dir_path: Path | None = None) -> dict[str, Any]:
    raw_binding = dict(binding) if isinstance(binding, Mapping) else rexenv_binding_for_instance(instance)
    target_wp = wp_dir_path if wp_dir_path is not None else _wp_dir_for_instance(instance)
    return rex_data.restore(
        client or RexClient(),
        raw_binding,
        target_wp,
        Path(snap_root),
        name,
    )


def rexenv_reset(instance: str, snap_root: Path, *, baseline_name: str = "@install",
                 client: RexClient | None = None,
                 binding: Mapping[str, Any] | None = None,
                 wp_dir_path: Path | None = None) -> dict[str, Any]:
    raw_binding = dict(binding) if isinstance(binding, Mapping) else rexenv_binding_for_instance(instance)
    target_wp = wp_dir_path if wp_dir_path is not None else _wp_dir_for_instance(instance)
    return rex_data.reset(
        client or RexClient(),
        raw_binding,
        target_wp,
        Path(snap_root),
        baseline_name=baseline_name,
    )


def rexenv_read_logs(instance: str, *, source: str = "nginx", lines: int = 200,
                     binding: Mapping[str, Any] | None = None,
                     log_root: Path | None = None,
                     wp_dir_path: Path | None = None) -> dict[str, Any]:
    raw_binding = dict(binding) if isinstance(binding, Mapping) else rexenv_binding_for_instance(instance)
    target_wp = wp_dir_path
    if target_wp is None and source == "wp-debug":
        # Only this source reads the docroot; the instance-wide logs need none.
        target_wp = _wp_dir_for_instance(instance)
    return rex_data.read_logs(
        raw_binding,
        log_root=log_root,
        wp_dir=target_wp,
        source=source,
        lines=lines,
    )
