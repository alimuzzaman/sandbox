"""Resolve the current owner context without remote registration or SSH."""
from __future__ import annotations

import os
from pathlib import Path
import stat
import sys

from .models import EndpointRefusal, OwnerLocal


def _owned_directory(path: Path, uid: int) -> None:
    try:
        observed = path.lstat()
    except OSError:
        raise EndpointRefusal("host_endpoint_invalid", "owner hosting directory is unavailable") from None
    if (not stat.S_ISDIR(observed.st_mode) or observed.st_uid != uid
            or stat.S_IMODE(observed.st_mode) & 0o022):
        raise EndpointRefusal("host_endpoint_invalid", "owner hosting directory has unsafe ownership or mode")


def owner_local() -> OwnerLocal:
    """Read the process context. This function creates no runtime state."""
    if sys.platform != "linux" or not hasattr(os, "geteuid") or os.getuid() != os.geteuid():
        raise EndpointRefusal("host_endpoint_invalid", "--here requires the Linux hosting owner process")
    from sandbox.core._paths import BASE, RUNTIME_DIR, ROOT
    from sandbox.resources.host_guard import host_runtime
    from sandbox.services.runtime_revision import runtime_revision
    from sandbox.services.host_identity import machine_identity
    from sandbox.core._docker import local_runtime_selection
    from sandbox.config.local_runtime import LocalRuntimeConfigError
    from sandbox.config.hosting_local import (
        LocalHostingConfigError, machine_local_hosting_provider,
    )
    from sandbox.core._config import _local_yaml

    try:
        if local_runtime_selection().remote_only:
            raise EndpointRefusal("host_endpoint_invalid", "this controller forbids local engine execution")
    except LocalRuntimeConfigError:
        raise EndpointRefusal("host_endpoint_invalid", "invalid local runtime selection") from None
    try:
        policy = machine_local_hosting_provider(_local_yaml())
    except LocalHostingConfigError:
        raise EndpointRefusal("host_local_policy_invalid", "invalid owner-machine hosting policy") from None
    if policy is None:
        raise EndpointRefusal("host_local_unconfigured",
                              "--here requires an explicit owner-machine hosting.local policy")
    home = Path(BASE)
    runtime = Path(RUNTIME_DIR)
    if (home != home.resolve() or runtime != home / "runtime"
            or host_runtime() != runtime):
        raise EndpointRefusal("host_endpoint_invalid", "owner runtime and hosting runtime do not agree")
    uid = os.geteuid()
    _owned_directory(home, uid)
    _owned_directory(runtime, uid)
    try:
        machine = machine_identity()
    except ValueError:
        raise EndpointRefusal("host_endpoint_invalid", "host identity is unavailable") from None
    return OwnerLocal(machine, uid, home, runtime_revision(Path(ROOT)), policy)


def require_current(endpoint: OwnerLocal, *, engine: bool = False) -> None:
    """Revalidate before effects and honor the existing local-engine preflight."""
    if owner_local() != endpoint:
        raise EndpointRefusal("host_endpoint_invalid", "owner endpoint identity or revision changed")
    if engine:
        from sandbox.core._docker import docker_daemon_preflight

        result = docker_daemon_preflight(environment=engine_environment(endpoint))
        if not result.get("ok"):
            raise EndpointRefusal(str(result.get("code") or "host_endpoint_invalid"),
                                  "owner hosting engine preflight failed")


def engine_environment(endpoint: OwnerLocal):
    """Pin preflight and effects to the same explicitly authorized Unix engine."""
    from sandbox.services.environment import compatible_subprocess_environment
    return compatible_subprocess_environment({
        "SANDBOX_HOME": str(endpoint.home),
        "DOCKER_HOST": "unix://" + endpoint.policy.engine_socket,
    })
