"""Selected-endpoint process and policy ports for shared hosted orchestration."""
from __future__ import annotations

from typing import Callable, TypeAlias

from .local import require_current
from .models import OwnerLocal
from .transport import LocalTransport

HostContext: TypeAlias = dict | OwnerLocal


def policy(context: HostContext) -> dict:
    """Local policy contains no invented registration, SSH or provisioned fields."""
    return context.policy.as_mapping() if isinstance(context, OwnerLocal) else context


def ready(context: HostContext) -> bool:
    if isinstance(context, OwnerLocal):
        require_current(context)
        return True
    return bool(context and context.get("provisioned"))


def control_ready(context: HostContext) -> bool:
    if isinstance(context, OwnerLocal):
        return False
    from sandbox.core import _remote
    return _remote.control_ready(context)


def has_transport(context: HostContext) -> bool:
    if isinstance(context, OwnerLocal):
        require_current(context)
        return True
    return bool(context and (context.get("ssh") or control_ready(context)))


def home(context: HostContext) -> str:
    if isinstance(context, OwnerLocal):
        require_current(context)
        return str(context.home)
    from sandbox.core import _remote
    return _remote.resolve_sandbox_home(context)


def metadata_name(context: HostContext, remote_name: str | None) -> str:
    if isinstance(context, OwnerLocal):
        if remote_name is not None:
            raise ValueError("local endpoint cannot carry a registered remote name")
        return "owner"
    if not isinstance(remote_name, str) or not remote_name:
        raise ValueError("registered remote name is required")
    return remote_name


def state_key(context: HostContext, remote_name: str | None, validated: dict) -> str:
    from sandbox.core import _hosting
    return _hosting.state_key(metadata_name(context, remote_name), validated)


def desired_runtime(context: HostContext, remote_name: str | None,
                    validated: dict, state: dict) -> dict:
    from sandbox.core import _hosting
    return _hosting.desired_runtime(validated, metadata_name(context, remote_name), state)


def run(context: HostContext, command: str, *, timeout: int = 180, input_data=None):
    if isinstance(context, OwnerLocal):
        return LocalTransport(context).run(command, timeout=timeout, input_data=input_data)
    from sandbox.core import _remote
    stdin = {} if input_data is None else {"input_data": input_data}
    return _remote.ssh_run(context, command, timeout=timeout, **stdin)


def stream(context: HostContext, command: str, *, timeout: int = 180,
           on_line: Callable | None = None):
    if isinstance(context, OwnerLocal):
        # The durable host job owns logs; no SSH child output is streamed to a
        # disconnected controller. Retained output remains bounded.
        result = LocalTransport(context).run(command, timeout=timeout)
        if on_line is not None:
            for line in result.stdout.splitlines():
                on_line(line)
        return result
    from sandbox.core import _remote
    return _remote.ssh_stream(context, command, timeout=timeout, on_line=on_line)


def process(context: HostContext, command: str, *, timeout: int = 180, input_data=None):
    if isinstance(context, OwnerLocal):
        return LocalTransport(context).run(command, timeout=timeout, input_data=input_data)
    from sandbox.core import _remote
    return _remote.ssh_process(context, command, timeout=timeout, input_data=input_data)
