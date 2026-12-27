"""Bounded execution of generated hosting programs on an explicit endpoint.

Only application-owned control programs enter this port. User exec argv and
binary stdin use the tracked hosted exec service, not a control-program request.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
from pathlib import Path, PurePosixPath
import shlex
import tempfile
from typing import Protocol

from sandbox.services.process import BoundedProcessRunner, ProcessResult

from .local import engine_environment, owner_local, require_current
from .manifest import require_operation
from .models import Endpoint, EndpointRefusal, OwnerLocal, RegisteredRemote, Selection

_PROGRAM_LIMIT = 1 << 20
_INPUT_LIMIT = 1 << 20


def _control_request(command: str, timeout: float, input_data: str | bytes | None,
                     max_output: int = 1 << 20) -> bytes | None:
    # Lifetime replies can use a hex frame for the same 768 KiB of compressed data.
    if type(max_output) is not int or not 0 < max_output <= (1 << 20) * 3 // 2:
        raise EndpointRefusal("host_endpoint_invalid", "invalid hosting control output limit")
    if (not isinstance(command, str) or not command or "\x00" in command
            or len(command.encode("utf-8")) > _PROGRAM_LIMIT):
        raise EndpointRefusal("host_endpoint_invalid", "invalid hosting control program")
    if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout) or not 0 < timeout <= 3600):
        raise EndpointRefusal("host_endpoint_invalid", "invalid hosting control timeout")
    if input_data is None:
        return None
    if not isinstance(input_data, (str, bytes)):
        raise EndpointRefusal("host_endpoint_invalid", "invalid hosting control input")
    payload = input_data.encode("utf-8") if isinstance(input_data, str) else input_data
    if len(payload) > _INPUT_LIMIT:
        raise EndpointRefusal("host_endpoint_invalid", "hosting control input is oversized")
    return payload


class EndpointTransport(Protocol):
    @property
    def endpoint(self) -> Endpoint: ...

    def home(self) -> str: ...

    def owner_context(self) -> OwnerLocal: ...

    def run(self, command: str, *, timeout: float = 60,
            input_data: str | bytes | None = None, max_output: int = 1 << 20) -> ProcessResult: ...


@dataclass(frozen=True)
class LocalTransport:
    endpoint: OwnerLocal

    def home(self) -> str:
        require_current(self.endpoint)
        return str(self.endpoint.home)

    def owner_context(self) -> OwnerLocal:
        require_current(self.endpoint)
        return self.endpoint

    def run(self, command: str, *, timeout: float = 60,
            input_data: str | bytes | None = None, max_output: int = 1 << 20) -> ProcessResult:
        payload = _control_request(command, timeout, input_data, max_output)
        require_current(self.endpoint, engine=True)
        runner = BoundedProcessRunner(max_output=max_output, terminate_on_output_limit=True)
        environment = engine_environment(self.endpoint)
        argv = ("/bin/sh", "-c", command)
        if payload is None:
            return runner.run(argv, timeout=timeout, env=environment, json_output=True)
        # Private, unlinked descriptor: request bytes never enter argv or logs.
        with tempfile.TemporaryFile() as stream:
            stream.write(payload)
            stream.seek(0)
            return runner.run(argv, timeout=timeout, env=environment,
                              stdin=stream.fileno(), json_output=True)


@dataclass(frozen=True)
class RemoteTransport:
    endpoint: RegisteredRemote

    def _registration(self) -> dict:
        from sandbox.core import _remote

        record = _remote.get_remote(self.endpoint.name)
        if not isinstance(record, dict) or record.get("provisioned") is not True:
            raise EndpointRefusal("host_endpoint_invalid", "registered hosting remote is unavailable")
        return record

    def home(self) -> str:
        from sandbox.core import _remote

        return _remote.resolve_sandbox_home(self._registration())

    def owner_context(self) -> OwnerLocal:
        from sandbox.core import _paths, _remote
        from sandbox.services.runtime_revision import runtime_revision
        from .context import OWNER_FRAME_PROGRAM, parse_owner_frame

        registration = self._registration()
        executable = _remote.remote_sb_path(registration)
        if not isinstance(executable, str) or not executable.startswith("/"):
            raise EndpointRefusal("host_endpoint_invalid", "installed owner source path is unavailable")
        source_root = str(PurePosixPath(executable).parent)
        command = shlex.join(("python3", "-c", OWNER_FRAME_PROGRAM, source_root))
        result = self.run(command, timeout=30)
        if (result.returncode != 0 or result.termination_reason is not None
                or result.stdout_truncated or result.stderr_truncated):
            raise EndpointRefusal("host_endpoint_invalid", "authenticated owner context is unavailable")
        return parse_owner_frame(result.stdout, revision=runtime_revision(Path(_paths.ROOT)))

    def run(self, command: str, *, timeout: float = 60,
            input_data: str | bytes | None = None, max_output: int = 1 << 20) -> ProcessResult:
        payload = _control_request(command, timeout, input_data, max_output)
        from sandbox.core import _remote

        record = self._registration()
        result = _remote.ssh_run_bounded(
            record, command, timeout=timeout, max_output=max_output,
        ) if payload is None else self._run_with_input(record, command, timeout, payload, max_output)
        return result

    @staticmethod
    def _run_with_input(record: dict, command: str, timeout: float, payload: bytes,
                        max_output: int) -> ProcessResult:
        from sandbox.core import _remote

        argv = tuple(_remote.ssh_command_args(record, command, multiplex=False))
        with tempfile.TemporaryFile() as stream:
            stream.write(payload)
            stream.seek(0)
            return BoundedProcessRunner(
                max_output=max_output, terminate_on_output_limit=True,
            ).run(argv, timeout=timeout, stdin=stream.fileno(), json_output=True)


def resolve(selection: Selection, operation: str) -> EndpointTransport:
    """Resolve only the explicitly selected endpoint; never fall back."""
    require_operation(selection, operation)
    if selection.endpoint == "local":
        return LocalTransport(owner_local())
    if selection.endpoint == "remote" and selection.remote is not None:
        return RemoteTransport(RegisteredRemote(selection.remote))
    raise EndpointRefusal("host_endpoint_invalid", "unresolved hosting endpoint")
