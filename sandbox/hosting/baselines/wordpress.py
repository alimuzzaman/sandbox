"""Fixed cold-layout admission and writer cessation for the WordPress driver.

No archive path, container name, image or service comes from a public request.
The held gate and target authority are checked before each lifecycle effect.
This module does not install a listener or grant baseline capability.
"""
from __future__ import annotations

from dataclasses import dataclass
import re
import math
import time

from . import BaselineError
from .targets import HostedSiteTarget


def _refuse():
    raise BaselineError("baseline_unsupported", "deployed storage or writer topology is unsupported")


@dataclass(frozen=True)
class ColdLayout:
    # Immutable runtime evidence is private baseline compatibility metadata.
    services: tuple[tuple[str, str, str], ...]
    running: tuple[str, ...]
    wordpress_volume: str
    database_volume: str

    def __post_init__(self):
        if (type(self.services) is not tuple or not self.services
                or any(type(item) is not tuple or len(item) != 3 for item in self.services)
                or type(self.running) is not tuple
                or any(not isinstance(item, str) for item in self.running)
                or len(set(self.running)) != len(self.running)):
            _refuse()
        for service, identity, image in self.services:
            if (not isinstance(service, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", service)
                    or not isinstance(identity, str) or not re.fullmatch(r"[0-9a-f]{64}", identity)
                    or not isinstance(image, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", image)):
                _refuse()
        if (len({item[0] for item in self.services}) != len(self.services)
                or len({item[1] for item in self.services}) != len(self.services)
                or not set(self.running) <= {item[0] for item in self.services}
                or any(not isinstance(volume, str)
                       or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,255}", volume)
                       for volume in (self.wordpress_volume, self.database_volume))
                or self.wordpress_volume == self.database_volume):
            _refuse()

    def as_mapping(self):
        return {"services": [list(item) for item in self.services], "running": list(self.running),
                "wordpress_volume": self.wordpress_volume, "database_volume": self.database_volume}


def inspect_layout(engine, target: HostedSiteTarget) -> ColdLayout:
    """Read every target container and volume before stopping a writer."""
    capability = target.capability
    services = {}
    running = []
    volume_names = {}
    for identity in engine.containers():
        observed = engine.container(identity)
        service = observed.get("service")
        if service not in target.services or service in services:
            _refuse()
        image = observed.get("image")
        labels = observed.get("labels") or {}
        state = observed.get("state") or {}
        host = observed.get("host_config") or {}
        restart = host.get("RestartPolicy")
        if (not isinstance(image, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", image)
                or labels.get("com.docker.compose.oneoff") not in {"False", "false"}
                or not isinstance(labels.get("com.docker.compose.config-hash"), str)
                or not re.fullmatch(r"[0-9a-f]{64}", labels["com.docker.compose.config-hash"])
                or host.get("Privileged") is not False
                or host.get("Devices") not in (None, []) or host.get("CapAdd") not in (None, [])
                or host.get("NetworkMode") in {"host", "none"}
                or not isinstance(host.get("NetworkMode"), str)
                or host["NetworkMode"].startswith("container:")
                or type(restart) is not dict or restart.get("Name") not in {"no", "unless-stopped"}
                or any(state.get(key) is not False for key in ("Paused", "Restarting", "Dead", "OOMKilled"))):
            _refuse()
        if service in target.init_services:
            if (state.get("Status") != "exited" or state.get("Running") is not False
                    or type(state.get("ExitCode")) is not int or state["ExitCode"] != 0
                    or restart.get("Name") != "no"):
                _refuse()
        elif state.get("Status") != "running" or state.get("Running") is not True:
            _refuse()
        else:
            running.append(service)
        ports = host.get("PortBindings")
        if service == capability.wordpress_service:
            if (type(ports) is not dict or len(ports) != 1
                    or any(not isinstance(key, str) or not re.fullmatch(r"[0-9]{1,5}/tcp", key) for key in ports)):
                _refuse()
            bindings = next(iter(ports.values()))
            if (type(bindings) is not list or not 1 <= len(bindings) <= 2
                    or any(type(binding) is not dict or set(binding) != {"HostIp", "HostPort"}
                           or binding["HostIp"] not in {"127.0.0.1", "::1"}
                           or binding["HostPort"] != str(target.loopback_port) for binding in bindings)
                    or len({binding["HostIp"] for binding in bindings}) != len(bindings)):
                _refuse()
        elif ports not in (None, {}):
            _refuse()
        database = service == capability.database_service
        expected_destination = "/var/lib/mysql" if database else "/var/www/html"
        expected_key = capability.database_volume if database else capability.wordpress_volume
        mounts = observed.get("mounts")
        if type(mounts) is not list or len(mounts) != 1:
            _refuse()
        mount = mounts[0]
        if (mount.get("Type") != "volume" or mount.get("Destination") != expected_destination
                or mount.get("RW") is not True or not isinstance(mount.get("Name"), str)):
            _refuse()
        volume = engine.volume(mount["Name"])
        if (volume.get("driver") != "local" or volume.get("scope") != "local"
                or volume.get("options") is not False or volume.get("volume") != expected_key):
            _refuse()
        if expected_key in volume_names and volume_names[expected_key] != mount["Name"]:
            _refuse()
        volume_names[expected_key] = mount["Name"]
        services[service] = (service, identity, image)
    if (set(services) != set(target.services)
            or set(volume_names) != {capability.wordpress_volume, capability.database_volume}
            or volume_names[capability.wordpress_volume] == volume_names[capability.database_volume]):
        _refuse()
    for logical, name in volume_names.items():
        expected_users = {identity for service, identity, _image in services.values()
                          if (service == capability.database_service) == (logical == capability.database_volume)}
        if set(engine.volume_users(name)) != expected_users:
            _refuse()
    return ColdLayout(tuple(sorted(services.values())), tuple(sorted(running)),
                      volume_names[capability.wordpress_volume], volume_names[capability.database_volume])


def stop_writers(engine, target: HostedSiteTarget, layout: ColdLayout, *, require_authority):
    """Stop every active writer before the clean database stop, without Compose."""
    require_authority()
    if inspect_layout(engine, target) != layout:
        raise BaselineError("baseline_target_changed", "deployed writer identities changed")
    identities = {service: identity for service, identity, _image in layout.services}
    for service in (*sorted(set(layout.running) - {target.capability.database_service}),
                    target.capability.database_service):
        require_authority()
        engine.stop(identities[service], clean_database=service == target.capability.database_service)
    require_stopped(engine, layout, require_authority=require_authority)


def require_stopped(engine, layout: ColdLayout, *, require_authority):
    require_authority()
    if set(engine.containers()) != {identity for _service, identity, _image in layout.services}:
        raise BaselineError("baseline_target_changed", "target container inventory changed")
    known = {identity for _service, identity, _image in layout.services}
    if (not set(engine.volume_users(layout.wordpress_volume)) <= known
            or not set(engine.volume_users(layout.database_volume)) <= known):
        raise BaselineError("baseline_writer_busy", "another container can write target storage")
    for _service, identity, image in layout.services:
        current = engine.container(identity)
        state = current.get("state") or {}
        if (current.get("image") != image or state.get("Running") is not False
                or any(state.get(key) is not False for key in ("Paused", "Restarting", "Dead"))):
            raise BaselineError("baseline_writer_busy", "writer cessation is not proven")


def wait_database_ready(engine, target: HostedSiteTarget, layout: ColdLayout, *, require_authority,
                        deadline: float):
    """Repeat read-only health observations, never replay a database command."""
    if type(deadline) is not float or not math.isfinite(deadline):
        _refuse()
    deadline = min(deadline, time.monotonic() + 60)
    identities = {service: identity for service, identity, _image in layout.services}
    while True:
        require_authority()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise BaselineError("baseline_database_unready", "database readiness deadline expired")
        ready = engine.database_ready(identities[target.capability.database_service],
                                      target.capability.database_service, timeout=min(5.0, remaining))
        require_authority()
        if ready is True:
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise BaselineError("baseline_database_unready", "database readiness deadline expired")
        time.sleep(min(0.1, remaining))


def restart_previous(engine, target: HostedSiteTarget, layout: ColdLayout, *, require_authority,
                     deadline: float):
    """Restart only the original running set; never rerun an exited initializer."""
    require_stopped(engine, layout, require_authority=require_authority)
    identities = {service: identity for service, identity, _image in layout.services}
    for service in (target.capability.database_service,
                    *sorted(set(layout.running) - {target.capability.database_service})):
        if service not in layout.running:
            continue
        require_authority()
        engine.start(identities[service])
        if service == target.capability.database_service:
            wait_database_ready(engine, target, layout, require_authority=require_authority, deadline=deadline)
    require_authority()
    if inspect_layout(engine, target) != layout:
        raise BaselineError("baseline_target_changed", "restarted writer topology changed")
