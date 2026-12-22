"""Controller-local options a remote job passes to its source deploy.

Kept out of ``remote_jobs.py`` on purpose: that module is fingerprinted by
``sandbox.remote_runtime.shapes``, and these keywords never cross the wire, so
they must not count as a control-protocol change.
"""
from __future__ import annotations

import inspect
from typing import Callable


def job_deploy_options(deploy: Callable, *, start_ref: str | None = None) -> dict:
    """Keywords for ``deploy`` when it accepts them.

    A job runs the exact deployed tree, so a diverged remote branch is not a
    reason to refuse it (see ``deploy_exact_working_tree(diverged_fallback=)``).
    ``start_ref`` only pushes the commit there; the workspace is staged from it.
    """
    try:
        parameters = list(inspect.signature(deploy).parameters.values())
    except (TypeError, ValueError):
        return {}
    names = {p.name for p in parameters}
    everything = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in parameters)
    options = {"diverged_fallback": True, **({"start_ref": start_ref} if start_ref else {})}
    return {name: value for name, value in options.items() if everything or name in names}


def run_with_input(ssh_run: Callable, remote: dict, command: str, timeout: int, data: bytes):
    """One command with bytes on its stdin; its output is text like any other's."""
    result = ssh_run(remote, command, timeout=timeout, input_data=data)
    for stream in ("stdout", "stderr"):
        value = getattr(result, stream, "")
        if isinstance(value, bytes):
            setattr(result, stream, value.decode(errors="replace"))
    return result


def own_start_ref(remote: dict) -> str | None:
    """A ref for one start, when the remote builds a job's workspace itself."""
    from sandbox.workspaces.staged_source import CONTRACT, new_start_ref
    return new_start_ref() if CONTRACT in (remote.get("capabilities") or ()) else None
