"""Owner-bound Unix Engine port for hosted baseline and tracked exec services.

No network endpoint, generic API path, environment override or host mount comes
from a caller. Connection setup follows the existing local-engine preflight.
Raw Engine errors/inspection documents are never copied into public evidence.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import http.client
import json
import math
import os
import re
import secrets
import select
import socket
import struct
import threading
import time
from urllib.parse import quote, urlencode

from . import BaselineError
from sandbox.hosting.endpoints.authority import CanonicalTarget
from sandbox.hosting.endpoints.local import require_current
from sandbox.hosting.endpoints.models import OwnerLocal

_ID = re.compile(r"[0-9a-f]{64}\Z")
_MAX_JSON = 4 << 20
_CAPTURE = 1 << 20
_VERSION = "v1.45"

# Isolated Python is part of Miu's trusted image, alongside the receiver. The
# second acknowledgement prevents a line reader from consuming caller bytes.
# A raw HTTP 101 is not proof the Engine has started this process.
_TRAMPOLINE = r"""import os,sys,time
nonce=sys.argv[1]; deadline=float(sys.argv[2]); args=sys.argv[3:]
if not args or not os.access('/usr/bin/timeout',os.X_OK): os._exit(125)
os.write(1,('SB_READY_'+nonce+'\n').encode())
expected=('SB_GO_'+nonce+'\n').encode(); actual=b''
while len(actual)<len(expected):
 block=os.read(0,1)
 if not block: os._exit(125)
 actual+=block
if actual!=expected: os._exit(125)
remaining=deadline-time.monotonic()
if remaining<=0: os._exit(125)
os.write(1,('SB_ACK_'+nonce+'\n').encode())
os.execv('/usr/bin/timeout',['timeout','--signal=KILL','--',str(remaining),*args])
"""


def _refuse(message="hosted engine evidence is unavailable"):
    raise BaselineError("baseline_engine_unavailable", message)


def _identity(value):
    if not isinstance(value, str) or not _ID.fullmatch(value):
        _refuse("invalid engine object identity")
    return value


class _Connection(http.client.HTTPConnection):
    def __init__(self, owner: OwnerLocal, *, timeout: float = 30):
        super().__init__("localhost", timeout=timeout)
        self.owner = owner

    def connect(self):
        require_current(self.owner)
        connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            connection.settimeout(self.timeout)
            connection.connect(self.owner.policy.engine_socket)
            pid, uid, _gid = struct.unpack("3i", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            if pid <= 0 or uid not in {0, self.owner.uid}:
                _refuse("selected engine peer is not owned by this host authority")
            self.sock = connection
        except BaseException:
            connection.close()
            raise


@dataclass(frozen=True)
class ExecCapture:
    stdout: bytes
    stderr: bytes
    stdout_truncated: bool
    stderr_truncated: bool


class ExecStream:
    def __init__(self, connection, response, exec_id: str, nonce: str, timeout: int, *,
                 deadline: float, require_authority, abort):
        self.connection, self.response = connection, response
        self.exec_id, self.nonce = exec_id, nonce
        if (not callable(require_authority) or not callable(abort)
                or type(deadline) is not float or not math.isfinite(deadline)
                or deadline <= time.monotonic()):
            _refuse("original exec authority is unavailable")
        self.deadline = min(deadline, time.monotonic() + timeout)
        self._require_authority, self._abort = require_authority, abort
        self._stop_monitor = threading.Event()
        self._lost = threading.Event()
        self._go_possible = threading.Event()
        self._ceased = threading.Event()
        self._monitor = None
        self._close_mutex = threading.RLock()
        self._abort_started = False
        self._ready = False
        self._output = {1: bytearray(), 2: bytearray()}
        self._truncated = {1: False, 2: False}

    def close(self):
        self._stop_monitor.set()
        with self._close_mutex:
            abort = (self._go_possible.is_set() and not self._ceased.is_set()
                     and not self._abort_started)
            if abort:
                self._abort_started = True
            if self.connection.sock is not None:
                try:
                    self.connection.sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
            self.response.close()
            self.connection.close()
        if abort:
            try:
                self._abort()
            except BaseException:
                pass  # No cessation claim or release follows an unknown cleanup.
        if self._monitor is not None and threading.current_thread() is not self._monitor:
            self._monitor.join(timeout=12)

    def _authority(self):
        if self._lost.is_set() or time.monotonic() >= self.deadline:
            _refuse("original exec authority expired or was revoked")
        self._require_authority()
        if time.monotonic() >= self.deadline:
            _refuse("original exec authority expired or was revoked")

    def _supervise(self):
        while not self._stop_monitor.wait(0.1):
            try:
                self._authority()
            except BaseException:
                self._lost.set()
                self.close()
                return

    def acknowledge_cessation(self, observed):
        if (type(observed) is not dict or observed.get("ID") != self.exec_id
                or observed.get("Running") is not False or type(observed.get("ExitCode")) is not int):
            _refuse("exec cessation evidence is unavailable")
        self._ceased.set()

    def _read(self, length: int, *, allow_eof=False):
        self._authority()
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("hosted exec stream deadline exceeded")
        self.connection.sock.settimeout(remaining)
        body = self.response.fp.read(length)
        self._authority()
        if allow_eof and body == b"":
            return None
        if len(body) != length:
            _refuse("hosted exec stream ended inside a frame")
        return body

    def _frame(self):
        header = self._read(8, allow_eof=True)
        if header is None:
            return None
        channel, reserved, length = header[0], header[1:4], struct.unpack(">I", header[4:])[0]
        if channel not in {1, 2} or reserved != b"\0\0\0" or length > 16 << 20:
            _refuse("hosted exec returned invalid multiplexed framing")
        return channel, self._read(length)

    def _capture_block(self, channel: int, block: bytes):
        remaining = _CAPTURE - len(self._output[channel])
        self._output[channel].extend(block[:remaining])
        self._truncated[channel] |= len(block) > remaining

    def _marker(self, expected: bytes, *, command_output: bool = False):
        received = bytearray()
        while len(received) < len(expected):
            frame = self._frame()
            if frame is None:
                _refuse("trusted hosted exec handshake did not complete")
            channel, block = frame
            if channel == 2:
                # After GO the command may emit stderr before the Engine
                # delivers its stdout ACK frame. Preserve it as private output.
                if not command_output:
                    _refuse("unexpected data in hosted exec handshake")
                self._capture_block(channel, block)
                continue
            needed = len(expected) - len(received)
            received.extend(block[:needed])
            if bytes(received) != expected[:len(received)]:
                _refuse("trusted hosted exec handshake did not match")
            residual = block[needed:]
            if residual and not command_output:
                _refuse("unexpected data in hosted exec handshake")
            if residual:
                self._capture_block(channel, residual)

    def acknowledge_start(self, acknowledge):
        self._authority()
        self._monitor = threading.Thread(target=self._supervise, daemon=True)
        self._monitor.start()
        self._marker(("SB_READY_" + self.nonce + "\n").encode())
        # Receiving this marker proves the fixed foreground trampoline ran.
        # Authority persists that acknowledgement before it grants caller work.
        acknowledge(self.exec_id)
        self._authority()
        # Mark uncertainty before I/O; partial delivery cannot authorize retry.
        self._go_possible.set()
        self.connection.sock.sendall(("SB_GO_" + self.nonce + "\n").encode())
        self._marker(("SB_ACK_" + self.nonce + "\n").encode(), command_output=True)
        self._ready = True

    def capture(self, stdin: int | None) -> ExecCapture:
        if not self._ready:
            _refuse("hosted exec was not acknowledged")
        stopped = threading.Event()
        input_errors = []

        def forward_input():
            try:
                if stdin is not None:
                    os.fstat(stdin)
                    while not stopped.is_set():
                        self._authority()
                        remaining = self.deadline - time.monotonic()
                        if remaining <= 0:
                            raise TimeoutError("hosted exec input deadline exceeded")
                        ready, _, _ = select.select([stdin], [], [], min(1, remaining))
                        if not ready:
                            continue
                        block = os.read(stdin, 65536)
                        if not block:
                            break
                        self._authority()
                        self.connection.sock.sendall(block)
                self.connection.sock.shutdown(socket.SHUT_WR)
            except (OSError, ValueError) as exc:
                input_errors.append(type(exc).__name__)

        sender = threading.Thread(target=forward_input, daemon=True)
        sender.start()
        try:
            while True:
                frame = self._frame()
                if frame is None:
                    break
                channel, block = frame
                self._capture_block(channel, block)
        finally:
            stopped.set()
            sender.join(timeout=2)
            if sender.is_alive():
                self.close()
                sender.join(timeout=2)
        if sender.is_alive() or input_errors:
            _refuse("hosted exec input completion is unproven")
        return ExecCapture(bytes(self._output[1]), bytes(self._output[2]),
                           self._truncated[1], self._truncated[2])


class HostedEngine:
    def __init__(self, owner: OwnerLocal, target: CanonicalTarget):
        if CanonicalTarget.for_owner(owner, target.project, target.environment) != target:
            _refuse("engine target does not belong to the owner")
        require_current(owner, engine=True)
        self.owner, self.target = owner, target
        self.compose_project = f"sandbox-host-{target.project}-{target.environment}"
        self._execs = {}
        self._workers = {}
        self._worker_started: set[str] = set()
        self._started: set[str] = set()
        self._exec_mutex = threading.Lock()

    @contextmanager
    def _request(self, method, path, *, payload=None, timeout=30, before_effects=None):
        connection = _Connection(self.owner, timeout=timeout)
        body = None if payload is None else json.dumps(payload, separators=(",", ":"), allow_nan=False).encode()
        if body is not None and len(body) > _MAX_JSON:
            _refuse("engine request exceeds its limit")
        try:
            if before_effects is not None:
                connection.connect()
                before_effects()
            connection.request(method, "/" + _VERSION + path, body=body,
                               headers={"Content-Type": "application/json", "Connection": "close"})
            response = connection.getresponse()
            try:
                if not 200 <= response.status < 300:
                    _refuse("hosted engine operation was refused")
                yield response
            finally:
                response.close()
        finally:
            connection.close()

    def _json(self, method, path, *, payload=None, timeout=30, before_effects=None):
        with self._request(method, path, payload=payload, timeout=timeout, before_effects=before_effects) as response:
            body = response.read(_MAX_JSON + 1)
        if len(body) > _MAX_JSON:
            _refuse("engine evidence exceeds its limit")
        try:
            return json.loads(body) if body else None
        except (ValueError, UnicodeError):
            _refuse("engine evidence is malformed")

    def containers(self) -> tuple[str, ...]:
        query = urlencode({"all": "1", "filters": json.dumps({"label": [
            "com.docker.compose.project=" + self.compose_project]}, separators=(",", ":"))})
        records = self._json("GET", "/containers/json?" + query)
        if type(records) is not list or len(records) > 128:
            _refuse("hosted container inventory is unavailable")
        result = tuple(_identity(row.get("Id")) for row in records if type(row) is dict)
        if len(result) != len(records) or len(set(result)) != len(result):
            _refuse("hosted container inventory is invalid")
        return result

    def volume(self, name: str) -> dict:
        """Bounded ownership evidence only; never expose an Engine host path."""
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,255}", name):
            _refuse("invalid named volume identity")
        value = self._json("GET", "/volumes/" + quote(name, safe=""))
        if type(value) is not dict or value.get("Name") != name:
            _refuse("named volume identity does not match")
        labels = value.get("Labels")
        if type(labels) is not dict or labels.get("com.docker.compose.project") != self.compose_project:
            _refuse("named volume belongs to another target")
        return {"name": name, "driver": value.get("Driver"), "scope": value.get("Scope"),
                "options": bool(value.get("Options")),
                "project": labels.get("com.docker.compose.project"),
                "volume": labels.get("com.docker.compose.volume")}

    def worker_image(self, image_id: str) -> dict:
        """Inspect the exact already-local pin; this port never pulls an image."""
        if not isinstance(image_id, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", image_id):
            _refuse("invalid worker image identity")
        observed = self._json("GET", "/images/" + image_id + "/json")
        if type(observed) is not dict or observed.get("Id") != image_id:
            _refuse("installed worker image identity changed")
        labels = (observed.get("Config") or {}).get("Labels") or {}
        if (observed.get("Config") or {}).get("Volumes") not in (None, {}):
            _refuse("worker image declares unapproved storage")
        return {"image_id": image_id, "platform": str(observed.get("Os")) + "/" + str(observed.get("Architecture")),
                "source_digest": labels.get("org.sandbox.baseline.worker.source"),
                "protocol": 1 if labels.get("org.sandbox.baseline.worker.protocol") == "1" else None}

    def create_worker(self, release, layout, archive, scratch, *, action, nonce, deadline,
                      request_id, require_authority) -> str:
        from .release import VerifiedWorkerRelease
        from .storage import WorkerMount
        from .wordpress import ColdLayout
        if (type(release) is not VerifiedWorkerRelease or release._owner != self.owner
                or type(layout) is not ColdLayout or type(archive) is not WorkerMount or type(scratch) is not WorkerMount
                or archive.repository.target != self.target or scratch.repository.target != self.target
                or archive.repository.incarnation != scratch.repository.incarnation
                or action not in {"capture", "inspect", "restore"}
                or not isinstance(nonce, str) or not re.fullmatch(r"[0-9a-f]{32}", nonce)
                or not isinstance(request_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,63}", request_id)
                or type(deadline) is not float or not math.isfinite(deadline) or deadline <= time.monotonic()):
            _refuse("invalid isolated worker composition")

        def require():
            require_authority()
            release.require(effects=True)
            archive.require()
            scratch.require()

        require()
        mounts = [
            {"Type": "volume", "Source": layout.database_volume, "Target": "/scope/database",
             "ReadOnly": action != "restore", "VolumeOptions": {"NoCopy": True}},
            {"Type": "volume", "Source": layout.wordpress_volume, "Target": "/scope/wordpress",
             "ReadOnly": action != "restore", "VolumeOptions": {"NoCopy": True}},
            {"Type": "bind", "Source": str(archive.path), "Target": "/scope/archive", "ReadOnly": action != "capture"},
            {"Type": "bind", "Source": str(scratch.path), "Target": "/scope/scratch", "ReadOnly": False}]
        labels = {"org.sandbox.baseline.target": self.target.key,
                  "org.sandbox.baseline.incarnation": archive.repository.incarnation,
                  "org.sandbox.baseline.request": request_id, "org.sandbox.baseline.nonce": nonce}
        payload = {"Image": release.descriptor.image_id, "User": "0:0", "Tty": False,
                   "Entrypoint": ["/usr/bin/python3", "-I", "/opt/sandbox/sandbox/hosting/baselines/worker_entry.py"],
                   "Cmd": [nonce, repr(deadline)], "Env": [], "Labels": labels,
                   "AttachStdin": True, "AttachStdout": True, "AttachStderr": True,
                   "OpenStdin": True, "StdinOnce": True, "NetworkDisabled": True,
                   "Healthcheck": {"Test": ["NONE"]},
                   "HostConfig": {"NetworkMode": "none", "ReadonlyRootfs": True, "Privileged": False,
                                  "CapDrop": ["ALL"], "CapAdd": ["CHOWN", "DAC_OVERRIDE", "FOWNER"],
                                  "SecurityOpt": ["no-new-privileges:true"], "PidsLimit": 16,
                                  "Memory": 512 << 20, "MemorySwap": 512 << 20,
                                  "RestartPolicy": {"Name": "no"}, "AutoRemove": False,
                                  "LogConfig": {"Type": "none", "Config": {}}, "Mounts": mounts}}
        observed = self._json("POST", "/containers/create", payload=payload, before_effects=require)
        if type(observed) is not dict:
            _refuse("isolated worker identity was not returned")
        identity = _identity(observed.get("Id"))
        with self._exec_mutex:
            if identity in self._workers or identity in self._execs:
                _refuse("worker identity was unexpectedly reused")
            self._workers[identity] = {"payload": payload, "deadline": deadline, "release": release,
                                       "archive": archive, "scratch": scratch}
        self.worker_container(identity)
        return identity

    def worker_container(self, identity: str, *, timeout=10) -> dict:
        _identity(identity)
        with self._exec_mutex:
            recorded = self._workers.get(identity)
        if recorded is None:
            _refuse("worker does not belong to this actor")
        value = self._json("GET", "/containers/" + identity + "/json", timeout=timeout)
        expected = recorded["payload"]
        if type(value) is not dict or value.get("Id") != identity or value.get("Image") != expected["Image"]:
            _refuse("worker identity or release changed")
        config, host = value.get("Config") or {}, value.get("HostConfig") or {}
        state = value.get("State") or {}
        if (type(state) is not dict or state.get("Status") not in {"created", "running", "exited"}
                or any(state.get(key) is not False for key in ("Paused", "Restarting", "Dead"))):
            _refuse("worker lifecycle evidence is unavailable")
        if (any(config.get(key) != expected[key] for key in ("Entrypoint", "Cmd", "User", "Tty", "OpenStdin", "StdinOnce"))
                or any((config.get("Labels") or {}).get(key) != item for key, item in expected["Labels"].items())
                or host.get("Privileged") is not False or host.get("ReadonlyRootfs") is not True
                or host.get("NetworkMode") != "none" or (host.get("RestartPolicy") or {}).get("Name") != "no"
                or host.get("AutoRemove") is not False or host.get("PidsLimit") != 16
                or host.get("Memory") != 512 << 20 or host.get("MemorySwap") != 512 << 20
                or host.get("Devices") not in (None, []) or host.get("Binds") not in (None, [])
                or (host.get("LogConfig") or {}).get("Type") != "none"
                or type(host.get("CapAdd")) is not list or type(host.get("CapDrop")) is not list
                or {item.removeprefix("CAP_") for item in host["CapAdd"]} != {"CHOWN", "DAC_OVERRIDE", "FOWNER"}
                or {item.removeprefix("CAP_") for item in host["CapDrop"]} != {"ALL"}
                or not any(item in {"no-new-privileges", "no-new-privileges:true"}
                           for item in host.get("SecurityOpt") or [])
                or (config.get("Healthcheck") or {}).get("Test") != ["NONE"]):
            _refuse("isolated worker containment changed")
        mounts = value.get("Mounts")
        if type(mounts) is not list or len(mounts) != 4:
            _refuse("isolated worker storage changed")
        by_destination = {mount.get("Destination"): mount for mount in mounts if type(mount) is dict}
        if len(by_destination) != 4:
            _refuse("isolated worker storage changed")
        for mount in expected["HostConfig"]["Mounts"]:
            observed = by_destination.get(mount["Target"], {})
            source_key = "Name" if mount["Type"] == "volume" else "Source"
            if (observed.get("Type") != mount["Type"] or observed.get(source_key) != mount["Source"]
                    or observed.get("RW") is not (not mount["ReadOnly"])):
                _refuse("isolated worker mount identity changed")
        return {"ID": identity, "Running": state.get("Running"), "ExitCode": state.get("ExitCode"),
                "Pid": state.get("Pid"), "Status": state.get("Status"),
                "Paused": state.get("Paused"), "Restarting": state.get("Restarting"), "Dead": state.get("Dead")}

    def start_worker(self, identity: str, acknowledge, *, require_authority) -> ExecStream:
        current = self.worker_container(identity)
        if current["Status"] != "created" or current["Running"] is not False:
            _refuse("worker is not newly created")
        with self._exec_mutex:
            if identity in self._worker_started:
                _refuse("worker start was already dispatched")
            self._worker_started.add(identity)
            recorded = self._workers[identity]

        def require():
            require_authority()
            recorded["release"].require(effects=True)
            recorded["archive"].require()
            recorded["scratch"].require()

        require()
        connection = _Connection(self.owner, timeout=10)
        stream = None
        try:
            # Attach before start to retain READY without using a log driver.
            # Moby v26.1 daemon/attach.go supports pre-start stream attachment.
            path = "/" + _VERSION + "/containers/" + identity + "/attach?stream=1&stdin=1&stdout=1&stderr=1"
            connection.request("POST", path, b"", {"Connection": "Upgrade", "Upgrade": "tcp"})
            response = connection.getresponse()
            if response.status != 101 or connection.sock is None or response.fp is None:
                response.close()
                _refuse("worker stream upgrade was not acknowledged")
            stream = ExecStream(connection, response, identity, recorded["payload"]["Cmd"][0], 3600,
                                deadline=recorded["deadline"], require_authority=require,
                                abort=lambda: self.kill_worker(identity))
            self._json("POST", "/containers/" + identity + "/start", before_effects=require)
            stream.acknowledge_start(acknowledge)
            return stream
        except BaseException:
            if stream is not None:
                stream.close()
            connection.close()
            raise

    def inspect_worker_terminal(self, identity: str) -> dict:
        current = self.worker_container(identity)
        if (identity not in self._worker_started or current["Status"] != "exited"
                or current["Running"] is not False or type(current["Pid"]) is not int or current["Pid"] != 0):
            _refuse("subsequent worker cessation is not proven")
        return current

    def kill_worker(self, identity: str):
        if identity not in self._workers:
            _refuse("worker cleanup identity is unknown")
        try:
            self._json("POST", "/containers/" + _identity(identity) + "/kill?signal=KILL", timeout=5)
        except (BaselineError, OSError, http.client.HTTPException):
            pass
        current = self.worker_container(identity, timeout=5)
        if current["Running"] is not False or current["Pid"] != 0:
            _refuse("worker cleanup cessation is unproven")

    def remove_worker(self, identity: str, *, require_authority):
        self.inspect_worker_terminal(identity)
        self._json("DELETE", "/containers/" + identity + "?force=0&v=0", before_effects=require_authority)
        with self._exec_mutex:
            self._workers.pop(identity, None)

    def volume_users(self, name: str) -> tuple[str, ...]:
        # Inventory includes stopped containers and targets outside this project.
        # Volume labels alone do not prove that no other container can write it.
        self.volume(name)
        query = urlencode({"all": "1", "filters": json.dumps({"volume": [name]}, separators=(",", ":"))})
        records = self._json("GET", "/containers/json?" + query)
        if type(records) is not list or len(records) > 128:
            _refuse("named volume writer inventory is unavailable")
        result = tuple(_identity(row.get("Id")) for row in records if type(row) is dict)
        if len(result) != len(records) or len(set(result)) != len(result):
            _refuse("named volume writer inventory is invalid")
        return result

    def container(self, container_id: str, *, timeout: int = 30) -> dict:
        value = self._json("GET", "/containers/" + _identity(container_id) + "/json", timeout=timeout)
        if type(value) is not dict or value.get("Id") != container_id:
            _refuse("container identity does not match")
        config = value.get("Config") or {}
        labels = config.get("Labels") or {}
        if labels.get("com.docker.compose.project") != self.compose_project:
            _refuse("container belongs to another target")
        # Never return Config.Env, command payloads or raw error documents.
        state = value.get("State")
        mounts = value.get("Mounts")
        if type(state) is not dict or type(mounts) is not list:
            _refuse("container storage or lifecycle evidence is unavailable")
        return {"id": container_id, "service": labels.get("com.docker.compose.service"),
                "image": value.get("Image"),
                "database_health": {
                    "configured": (config.get("Healthcheck") or {}).get("Test") ==
                        ["CMD", "healthcheck.sh", "--connect", "--innodb_initialized"],
                    "ready": (state.get("Health") or {}).get("Status") == "healthy"},
                "labels": {key: labels.get(key) for key in (
                    "com.docker.compose.project", "com.docker.compose.service", "com.docker.compose.oneoff",
                    "com.docker.compose.config-hash")},
                "mounts": [{key: mount.get(key) for key in ("Type", "Name", "Destination", "RW")}
                           for mount in mounts if type(mount) is dict],
                "state": {key: state.get(key) for key in
                    ("Status", "Running", "Paused", "Restarting", "Dead", "OOMKilled", "ExitCode", "Pid")},
                "host_config": {key: (value.get("HostConfig") or {}).get(key) for key in
                    ("Privileged", "Binds", "Devices", "CapAdd", "NetworkMode", "PortBindings", "RestartPolicy")}}

    def create_exec(self, container_id: str, argv: tuple[str, ...], *, timeout: int, deadline: float) -> str:
        current = self.container(container_id)
        if (type(current["state"]) is not dict or current["state"].get("Running") is not True
                or type(argv) is not tuple or not argv or len(argv) > 256
                or any(not isinstance(value, str) or "\x00" in value for value in argv)
                or not argv[0] or sum(len(value.encode()) for value in argv) > 65536
                or type(timeout) is not int or not 1 <= timeout <= 3600
                or type(deadline) is not float or not math.isfinite(deadline)
                or deadline <= time.monotonic()):
            _refuse("hosted exec request is invalid")
        nonce = secrets.token_hex(16)
        payload = {"AttachStdin": True, "AttachStdout": True, "AttachStderr": True,
                   "Tty": False, "Privileged": False,
                   "Cmd": ["/usr/bin/python3", "-I", "-c", _TRAMPOLINE, nonce,
                           str(min(deadline, time.monotonic() + timeout)), *argv]}
        value = self._json("POST", "/containers/" + container_id + "/exec", payload=payload)
        if type(value) is not dict:
            _refuse("engine exec identity was not returned")
        identity = _identity(value.get("Id"))
        with self._exec_mutex:
            if identity in self._execs:
                _refuse("engine exec identity was unexpectedly reused")
            self._execs[identity] = (container_id, nonce, timeout, deadline)
        return identity

    def start_exec(self, exec_id: str, acknowledge, *, require_authority) -> ExecStream:
        _identity(exec_id)
        with self._exec_mutex:
            if exec_id not in self._execs:
                _refuse("engine exec was not created by this actor")
            if exec_id in self._started:
                _refuse("engine exec start was already dispatched")
            # Unknown delivery is not permission to retry this Engine start.
            self._started.add(exec_id)
            container, nonce, timeout, deadline = self._execs[exec_id]
        require_authority()
        connection = _Connection(self.owner, timeout=30)
        stream = None
        try:
            body = json.dumps({"Detach": False, "Tty": False}, separators=(",", ":")).encode()
            connection.request("POST", "/" + _VERSION + "/exec/" + exec_id + "/start", body,
                               {"Content-Type": "application/json", "Connection": "Upgrade", "Upgrade": "tcp"})
            response = connection.getresponse()
            if response.status != 101 or connection.sock is None or response.fp is None:
                response.close()
                _refuse("engine exec stream upgrade was not acknowledged")
            stream = ExecStream(connection, response, exec_id, nonce, timeout, deadline=deadline,
                                require_authority=require_authority,
                                abort=lambda: self.kill(container))
            stream.acknowledge_start(acknowledge)
            return stream
        except BaseException:
            if stream is not None:
                stream.close()
            connection.close()
            raise

    def inspect_exec(self, exec_id: str) -> dict:
        _identity(exec_id)
        if exec_id not in self._execs:
            _refuse("engine exec is not bound to this actor")
        value = self._json("GET", "/exec/" + exec_id + "/json", timeout=10)
        if (type(value) is not dict or value.get("ID") != exec_id
                or value.get("ContainerID") != self._execs[exec_id][0]):
            _refuse("engine exec inspection belongs to another container")
        return {key: value.get(key) for key in ("ID", "ContainerID", "Running", "ExitCode")}

    def stop(self, container_id: str, *, clean_database: bool = False) -> dict:
        before = self.container(container_id)["state"]
        if before.get("Running") is not False:
            self._json("POST", "/containers/" + container_id + "/stop?t=60", timeout=75)
        state = self.container(container_id)["state"]
        if (type(state) is not dict or state.get("Running") is not False
                or state.get("Paused") is not False or state.get("Restarting") is not False
                or state.get("Dead") is not False
                or (clean_database and (type(state.get("ExitCode")) is not int
                     or state.get("ExitCode") != 0 or state.get("OOMKilled") is not False))):
            _refuse("container cessation is not proven")
        return state

    def kill(self, container_id: str) -> dict:
        """Bounded cleanup of this original target after exec authority loss."""
        _identity(container_id)
        with self._exec_mutex:
            if not any(value[0] == container_id for value in self._execs.values()):
                _refuse("cleanup container is not bound to a tracked exec")
        try:
            self._json("POST", "/containers/" + container_id + "/kill?signal=KILL", timeout=5)
        except (BaselineError, OSError, http.client.HTTPException):
            pass  # No effect replay; collect fresh read-only cessation evidence.
        state = self.container(container_id, timeout=5)["state"]
        if (state.get("Running") is not False or state.get("Restarting") is not False
                or type(state.get("Pid")) is not int or state["Pid"] != 0):
            _refuse("aborted container cessation is not proven")
        return state

    def start(self, container_id: str) -> dict:
        before = self.container(container_id)["state"]
        if before.get("Running") is not True:
            self._json("POST", "/containers/" + container_id + "/start")
        state = self.container(container_id)["state"]
        if type(state) is not dict or state.get("Running") is not True:
            _refuse("container restart is not proven")
        return state

    def database_ready(self, container_id: str, service: str, *, timeout: float = 5) -> bool:
        observed = self.container(container_id, timeout=timeout)
        if observed["service"] != service or observed["database_health"]["configured"] is not True:
            raise BaselineError("baseline_unsupported", "fixed database readiness evidence is unavailable")
        state = observed["state"]
        return (state.get("Running") is True and observed["database_health"]["ready"] is True
                and all(state.get(key) is False for key in ("Paused", "Restarting", "Dead")))
