"""``sandbox-login@<target>.service``: the login gate as a hardened systemd unit.

The unit runs the same stdlib runtime file the Compose gate runs
(``sandbox/hosting/login_service/runtime.py``) on the host's Python 3, so a
native target needs no container engine for its gate. A short loader starts it
with three changes from the container defaults:

* the public listener binds ``127.0.0.1:<target_port + 3000>`` only;
* the health listener takes an ephemeral loopback port, because the container's
  fixed one would collide between targets (the unit state is the health signal);
* link and session records live in the unit's ``RuntimeDirectory`` on ``/run``
  (tmpfs), owned by the unit's ``DynamicUser``.

Files on the host, all derived from the validated target name:

* ``/etc/systemd/system/sandbox-login@<target>.service`` (0644)
* ``/etc/sandbox-login/<target>.env`` (0600, root): runtime config and secrets,
  read by systemd before it drops privileges, never put on a command line
* ``/usr/local/lib/sandbox-login/<target>/`` (0644): ``runtime.py`` and the loader

Every effect goes through an injectable runner, so callers decide whether it runs
here or over SSH. ``systemctl is-active`` exit 4 or ``LoadState=not-found`` reads
as cleanly absent.
"""
from __future__ import annotations

import base64
import json
import os
import subprocess
from pathlib import Path
from typing import Callable, Mapping, Sequence

from sandbox.hosting.native.models import (
    MIN_TARGET_PORT, LOGIN_PORT_OFFSET, NativeHostingError, login_unit_name, validate_target_name,
)

UNIT_DIRECTORY = "/etc/systemd/system"
ENVIRONMENT_DIRECTORY = "/etc/sandbox-login"
LIBRARY_ROOT = "/usr/local/lib/sandbox-login"
PYTHON = "/usr/bin/python3"
LOADER_FILE = "native_main.py"
RUNTIME_FILE = "runtime.py"
MEMORY_MAX = "128M"
SECRET_KEYS = ("SANDBOX_LOGIN_CAPTURE_CREDENTIAL", "SANDBOX_LOGIN_VOUCH_KEY")
COMMAND_TIMEOUT_SECONDS = 60
# systemctl is-active: 0 active, 3 not active, 4 no such unit.
IS_ACTIVE_NO_SUCH_UNIT = 4

NATIVE_LOADER = '''"""Start the Sandbox login runtime under systemd. Written by Sandbox; do not edit."""
import os
import sys


def refuse(code):
    print("refused code=" + code, file=sys.stderr, flush=True)
    raise SystemExit(1)


host, _, port = os.environ.get("SANDBOX_LOGIN_NATIVE_LISTEN", "").rpartition(":")
if host != "127.0.0.1" or not port.isdigit() or not 1 <= int(port) <= 65535:
    refuse("native_listen_invalid")
state = os.environ.get("RUNTIME_DIRECTORY", "").split(":")[0]
if not os.path.isabs(state) or not os.path.isdir(state):
    refuse("native_state_missing")
path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "runtime.py")
with open(path, "rb") as handle:
    code = compile(handle.read(), path, "exec")
runtime = {"__name__": "sandbox_login_runtime", "__file__": path}
exec(code, runtime)
defaults = getattr(runtime.get("create_servers"), "__kwdefaults__", None)
if (not callable(runtime.get("main")) or "STATE_DIRECTORY" not in runtime
        or not isinstance(defaults, dict) or "public_address" not in defaults
        or "health_address" not in defaults):
    refuse("native_runtime_incompatible")
runtime["STATE_DIRECTORY"] = state
defaults["public_address"] = ("127.0.0.1", int(port))
defaults["health_address"] = ("127.0.0.1", 0)
sys.argv = [path]
runtime["main"]()
'''

Runner = Callable[..., subprocess.CompletedProcess]


def _default_runner(argv: Sequence[str], *, timeout: float, input: str | None = None):
    # Own session, so a timeout can kill the whole group (sudo included).
    return subprocess.run(list(argv), input=input, capture_output=True, text=True,
                          timeout=timeout, check=False, start_new_session=True)


def unit_path(target_name: str) -> str:
    return f"{UNIT_DIRECTORY}/{login_unit_name(target_name)}"


def environment_path(target_name: str) -> str:
    return f"{ENVIRONMENT_DIRECTORY}/{validate_target_name(target_name)}.env"


def library_directory(target_name: str) -> str:
    return f"{LIBRARY_ROOT}/{validate_target_name(target_name)}"


def _login_port(value: object) -> int:
    if type(value) is not int or not MIN_TARGET_PORT + LOGIN_PORT_OFFSET <= value <= 65535:
        raise NativeHostingError("native_target_invalid",
                                 f"login port must be an integer from {MIN_TARGET_PORT + LOGIN_PORT_OFFSET} to 65535")
    return value


def render_unit(target_name: str, login_port: int, *, python: str = PYTHON) -> str:
    """The unit file text; secrets and runtime config stay in the 0600 environment file."""
    name = validate_target_name(target_name)
    port = _login_port(login_port)
    if not python.startswith("/") or any(ch.isspace() or ch in "%$\\'\";" for ch in python):
        raise NativeHostingError("native_target_invalid", "python must be an absolute path")
    library = library_directory(name)
    lines = [
        "# Written by Sandbox (native hosting). Do not edit; the next apply replaces it.",
        "[Unit]",
        f"Description=Sandbox login gate for hosted target {name}",
        "After=network.target",
        "StartLimitIntervalSec=300",
        "StartLimitBurst=5",
        "",
        "[Service]",
        "Type=simple",
        f"ExecStart={python} -I -B {library}/{LOADER_FILE}",
        f"Environment=SANDBOX_LOGIN_NATIVE_LISTEN=127.0.0.1:{port}",
        f"EnvironmentFile={environment_path(name)}",
        "DynamicUser=yes",
        "NoNewPrivileges=yes",
        "PrivateTmp=yes",
        "PrivateDevices=yes",
        "ProtectSystem=strict",
        "ProtectHome=yes",
        "ProtectKernelTunables=yes",
        "ProtectKernelModules=yes",
        "ProtectKernelLogs=yes",
        "ProtectControlGroups=yes",
        "ProtectClock=yes",
        "ProtectHostname=yes",
        "RestrictSUIDSGID=yes",
        "RestrictRealtime=yes",
        "RestrictNamespaces=yes",
        "LockPersonality=yes",
        "SystemCallArchitectures=native",
        "CapabilityBoundingSet=",
        "AmbientCapabilities=",
        "RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX",
        "UMask=0077",
        f"StateDirectory=sandbox-login/{name}",
        "StateDirectoryMode=0700",
        f"RuntimeDirectory=sandbox-login-{name}",
        "RuntimeDirectoryMode=0700",
        f"MemoryMax={MEMORY_MAX}",
        "TasksMax=64",
        "Restart=on-failure",
        "RestartSec=2",
        "",
        "[Install]",
        "WantedBy=multi-user.target",
        "",
    ]
    return "\n".join(lines)


def render_environment(config: Mapping, secrets: Mapping[str, str] | None = None) -> str:
    """``SANDBOX_LOGIN_*`` settings for the unit's EnvironmentFile.

    ``config`` is ``login_service.runtime_config(...)``. Secret values are single-quoted;
    a value systemd could not carry that way is refused without echoing it.
    """
    if not isinstance(config, Mapping):
        raise NativeHostingError("native_target_invalid", "login runtime config must be an object")
    encoded = base64.b64encode(json.dumps(dict(config), sort_keys=True,
                                          separators=(",", ":")).encode()).decode()
    lines = [f"SANDBOX_LOGIN_CONFIG={encoded}"]
    for key in sorted(secrets or {}):
        if key not in SECRET_KEYS:
            raise NativeHostingError("login_secret_unsupported", f"{key} is not a login gate secret")
        value = secrets[key]
        if not isinstance(value, str) or not value or not value.isprintable() \
                or any(ch in value for ch in "'\\"):
            raise NativeHostingError("login_secret_unsupported",
                                     f"{key} has characters the unit environment file cannot carry")
        lines.append(f"{key}='{value}'")
    return "\n".join(lines) + "\n"


def runtime_source() -> str:
    from sandbox.hosting import login_service
    return (Path(login_service.__file__).with_name(RUNTIME_FILE)).read_text()


def _parse_show(text: str) -> dict:
    values = {}
    for line in (text or "").splitlines():
        key, sep, value = line.partition("=")
        if sep:
            values[key.strip()] = value.strip()
    return values


class LoginUnitController:
    """Install, start, stop, remove and read ``sandbox-login@<target>.service``."""

    def __init__(self, runner: Runner | None = None, *, privileged: Sequence[str] | None = None,
                 timeout: float = COMMAND_TIMEOUT_SECONDS, systemctl: str = "systemctl"):
        self.runner = runner or _default_runner
        if privileged is None:
            geteuid = getattr(os, "geteuid", None)
            privileged = () if geteuid is not None and geteuid() == 0 else ("sudo", "-n")
        self.privileged = tuple(privileged)
        self.timeout = timeout
        self.systemctl = systemctl

    # -- effects -----------------------------------------------------------
    def _run(self, argv: Sequence[str], *, input: str | None = None, check: bool = True,
             privileged: bool = True):
        command = [*(self.privileged if privileged else ()), *argv]
        try:
            result = self.runner(command, timeout=self.timeout, input=input)
        except subprocess.TimeoutExpired:
            raise NativeHostingError("login_unit_timeout", f"{argv[0]} did not finish in {self.timeout}s") from None
        except OSError as exc:
            raise NativeHostingError("login_unit_unavailable", f"{argv[0]} could not run ({type(exc).__name__})") from None
        if check and getattr(result, "returncode", 1) != 0:
            tail = ((getattr(result, "stderr", "") or "").strip().splitlines() or [""])[-1][:300]
            raise NativeHostingError("login_unit_command_failed",
                                     f"{' '.join(argv[:2])} exited {getattr(result, 'returncode', '?')}"
                                     + (f": {tail}" if tail else ""))
        return result

    def _write(self, path: str, content: str, mode: str) -> None:
        # Content goes over stdin so secrets never reach argv.
        self._run(["install", "-D", "-m", mode, "-o", "root", "-g", "root", "/dev/stdin", path],
                  input=content)

    def install_or_update(self, target_name: str, login_port: int, config: Mapping,
                          secrets: Mapping[str, str] | None = None) -> dict:
        """Write the unit, its environment file and the runtime, then reload systemd.

        Rendering happens before the first write, so a refused input leaves the host as it was.
        Starting is separate (``start``).
        """
        name = validate_target_name(target_name)
        unit = render_unit(name, login_port)
        environment = render_environment(config, secrets)
        library = library_directory(name)
        files = [
            (f"{library}/{RUNTIME_FILE}", runtime_source(), "0644"),
            (f"{library}/{LOADER_FILE}", NATIVE_LOADER, "0644"),
            (environment_path(name), environment, "0600"),
            (unit_path(name), unit, "0644"),
        ]
        for path, content, mode in files:
            self._write(path, content, mode)
        self._run([self.systemctl, "daemon-reload"])
        return {"ok": True, "unit": login_unit_name(name), "login_port": login_port,
                "written": [path for path, _content, _mode in files]}

    def status(self, target_name: str) -> dict:
        unit = login_unit_name(target_name)
        view = {"unit": unit, "state": "unknown", "load_state": None, "active_state": None,
                "sub_state": None}
        try:
            active = self._run([self.systemctl, "is-active", unit], check=False, privileged=False)
            if getattr(active, "returncode", None) == IS_ACTIVE_NO_SUCH_UNIT:
                return {**view, "state": "absent", "load_state": "not-found"}
            shown = self._run([self.systemctl, "show", "--property=LoadState,ActiveState,SubState", unit],
                              check=False, privileged=False)
        except NativeHostingError as exc:
            return {**view, "error": exc.code}
        if getattr(shown, "returncode", 1) != 0:
            return view
        values = _parse_show(getattr(shown, "stdout", ""))
        view.update(load_state=values.get("LoadState"), active_state=values.get("ActiveState"),
                    sub_state=values.get("SubState"))
        if view["load_state"] == "not-found":
            view["state"] = "absent"
        elif view["active_state"] == "active":
            view["state"] = "active"
        elif view["active_state"] == "failed":
            view["state"] = "failed"
        elif view["active_state"] in ("activating", "reloading"):
            view["state"] = "activating"
        elif view["active_state"] in ("inactive", "deactivating"):
            view["state"] = "inactive"
        return view

    def start(self, target_name: str) -> dict:
        unit = login_unit_name(target_name)
        if self.status(target_name)["state"] == "absent":
            raise NativeHostingError("login_unit_absent", f"{unit} is not installed")
        self._run([self.systemctl, "reset-failed", unit], check=False)
        self._run([self.systemctl, "enable", "--now", unit])
        return self.status(target_name)

    def stop(self, target_name: str) -> dict:
        unit = login_unit_name(target_name)
        if self.status(target_name)["state"] == "absent":
            return {"unit": unit, "state": "absent", "load_state": "not-found",
                    "active_state": None, "sub_state": None}
        self._run([self.systemctl, "stop", unit])
        return self.status(target_name)

    def remove(self, target_name: str) -> dict:
        """Stop, disable and delete the unit and its files; verified absent afterwards."""
        name = validate_target_name(target_name)
        unit = login_unit_name(name)
        before = self.status(name)
        if before["state"] == "unknown":
            raise NativeHostingError("login_unit_status_unknown", f"could not read {unit}; nothing removed")
        if before["state"] != "absent":
            self._run([self.systemctl, "disable", "--now", unit])
        self._run(["rm", "-f", "--", unit_path(name), environment_path(name)])
        self._run(["rm", "-rf", "--", library_directory(name)])
        self._run([self.systemctl, "daemon-reload"])
        self._run([self.systemctl, "reset-failed", unit], check=False)
        after = self.status(name)
        if after["state"] != "absent":
            raise NativeHostingError("login_unit_still_present", f"{unit} is still loaded after removal")
        return {"ok": True, "unit": unit, "state": "absent", "was": before["state"]}
