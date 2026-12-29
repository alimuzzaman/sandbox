"""Allocate hosted network subnets on the host and render the Compose overlay."""
from __future__ import annotations

import ipaddress
import json
import shlex
import subprocess
from pathlib import PurePosixPath

from sandbox.core import _remote as remote
from sandbox.core._hosting import HostingRefusal
from sandbox.remote_network import override, program

_REFUSALS = {
    "docker_network_subnet_exhausted": "no free hosted subnet remains; "
                                      "remove an unused stack or assign another range",
    "range_compose_config_unavailable": "cannot resolve the hosted Compose networks",
    "range_inventory_unknown": "cannot verify the hosted network inventory",
    "range_network_collision": "the hosted network conflicts with its recorded subnet "
                               "or is owned by another stack; inspect the host's "
                               "network-range list before retrying",
    "range_override_invalid": "the hosted Compose model contains invalid network names",
    "range_request_invalid": "the hosted Compose network request is invalid",
    "range_state_invalid": "the host's network range state is invalid",
}


def _prepare(entry, home: str, project: str, *, compose_input: str | None = None,
             files: list[str] | None = None) -> dict[str, str]:
    request = {"op": "hosted-prepare", "project": project, "side_only": compose_input is None}
    if compose_input is not None:
        request["files"] = files
    unavailable = HostingRefusal("range_store_unavailable",
                                 "the hosted network range store did not return a valid result")
    try:
        reply = remote.ssh_run(entry, program.remote_command(request, home=home),
                               timeout=90, input_data=compose_input)
        value = json.loads(reply.stdout) if reply.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, ValueError, TypeError):
        raise unavailable from None
    if not isinstance(value, dict) or value.get("op") != request["op"]:
        raise unavailable
    if value.get("ok") is not True:
        code = value.get("code")
        if not isinstance(code, str) or code not in _REFUSALS:
            raise unavailable
        raise HostingRefusal(code, _REFUSALS[code])
    grants = value.get("grants")
    if not isinstance(grants, dict) or len(grants) > program.MAX_NETWORKS_PER_REQUEST:
        raise unavailable
    return grants


def compose_override(entry, *, home: str, project: str, source_dir: str,
                     compose_files: list[str], environment: str, base: str) -> str:
    files = [str(PurePosixPath(source_dir) / name) for name in compose_files]
    compose_input = json.dumps({"environment": environment, "override": base})
    grants = _prepare(entry, home, project, compose_input=compose_input, files=files)
    try:
        return base.rstrip("\n") + "\n" + override.render_subnets(grants) if grants else base
    except override.OverrideError as exc:
        raise HostingRefusal(exc.code, str(exc)) from None


def side_subnet(entry, home: str, project: str) -> str | None:
    grants = _prepare(entry, home, project)
    if not grants:
        return None
    subnet = grants.get("default")
    try:
        if len(grants) == 1 and isinstance(subnet, str):
            return str(ipaddress.IPv4Network(subnet))
    except ValueError:
        pass
    raise HostingRefusal("range_override_invalid", "the side network allocation is invalid")


def release_command(home: str, project: str, *, side_only: bool = False) -> str:
    state = shlex.quote(str(PurePosixPath(home) / "runtime/network-ranges/state.json"))
    command = program.remote_command(
        {"op": "hosted-release", "project": project, "side_only": side_only}, home=home)
    return f"if [ -f {state} ]; then {command}; fi"
