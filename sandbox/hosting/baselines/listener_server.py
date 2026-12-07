"""Serve inherited protected sockets; never discover or provision listeners.

This adapter has no public composition factory. Control requests are read-only
and cannot pass operations, tokens, engine identities, paths or callbacks.
Mutation stays in the trusted owner process with genuine durable-job context.
Installing a release descriptor alone does not enable owner-local commands.
"""
from __future__ import annotations

import json
import socketserver
import struct
import threading

from . import BaselineError
from .gate import BaselineGate
from .ingress import IngressProxy
from .listeners import GateListenerDescriptors
from .models import validate_request_id
from .operations import OwnerJobOperation
from .service import BaselineService

MAX_CONTROL_BYTES = 4096
_METHODS = frozenset({"authority-status", "baseline-status", "exec-status"})


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate field")
        result[key] = value
    return result


class _BoundedServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    """A fixed bound covers accepted and currently handled connections."""
    daemon_threads = False
    block_on_close = True

    def __init__(self, listener, handler, authenticate, *, limit):
        # BaseServer does not create, bind, unlink or listen on a socket.
        socketserver.BaseServer.__init__(self, "", handler)
        self.socket = listener.dup()
        self.authenticate = authenticate
        self._slots = threading.BoundedSemaphore(limit)

    def verify_request(self, request, client_address):
        try:
            request.settimeout(10)
            self.authenticate(request)
            return True
        except Exception:
            return False

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

    def handle_error(self, request, client_address):
        # No traceback containing private request data enters public logs.
        pass


class ProtectedGateServers:
    """Actual listener adapter with an explicit start/stop lifetime.

    The supervisor enters the gate first and retains its canonical actor lock.
    It must close these servers before leaving that gate. Restarting this
    adapter does not initialize, admit, release or recover any writer.
    """
    def __init__(self, descriptors: GateListenerDescriptors, service: BaselineService):
        if (type(descriptors) is not GateListenerDescriptors or type(service) is not BaselineService
                or type(service.gate) is not BaselineGate
                or service.target.fixed_identity() != descriptors._target.fixed_identity()
                or service.targets.owner != descriptors.release._owner):
            raise BaselineError("baseline_listener_unavailable", "listener composition does not match its target")
        self.descriptors, self.service, self.gate = descriptors, service, service.gate
        self._servers = []
        self._threads = []
        self._closed = False
        self._mutex = threading.RLock()

    def _require(self, *, effects=False):
        self.descriptors.require(effects=effects)
        # A document read from disk cannot substitute for the held actor lock.
        with self.gate._mutex:
            if (self.gate._writer is None or self.gate._publication_failed
                    or self.gate.repository.target != self.service.engine.target
                    or self.gate.repository.incarnation != self.service.target.incarnation):
                raise BaselineError("baseline_gate_unavailable", "live gate actor is unavailable")

    def inspect(self, document):
        """Private inspection schema; this is not an accepted public READY API."""
        self._require()
        if (type(document) is not dict or type(document.get("schema_version")) is not int
                or document["schema_version"] != 1 or document.get("method") not in _METHODS):
            raise BaselineError("baseline_request_invalid", "unsupported control request")
        method = document["method"]
        if method == "authority-status":
            if set(document) != {"schema_version", "method"}:
                raise BaselineError("baseline_request_invalid", "unexpected control fields")
            binding = json.loads(self.descriptors.release._binding_bytes)
            return {"schema_version": 1, "ok": False, "action": "authority-status",
                    "state": "unavailable", "code": "host_local_unavailable",
                    "installation_id": binding["installation_id"], "installation_incarnation": binding["incarnation"],
                    "runtime_revision": binding["runtime_revision"], "policy_digest": binding["policy_digest"],
                    "worker_release_digest": self.descriptors.release.descriptor.digest,
                    "incarnation": self.service.target.incarnation,
                    "missing": ["owner_dispatch_and_admission", "all_writer_lifecycle_integration",
                                "installed_runtime_acceptance"], **self.gate.safety()}
        if set(document) != {"schema_version", "method", "request_id"}:
            raise BaselineError("baseline_request_invalid", "unexpected control fields")
        request_id = validate_request_id(document["request_id"])
        result = (self.service.status(request_id) if method == "baseline-status"
                  else self.gate.inspect_exec(request_id))
        self._require()
        return result

    def _control_handler(self):
        adapter = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                try:
                    adapter.descriptors.authenticate_control(self.request)
                    header = self.rfile.read(4)
                    if len(header) != 4:
                        return
                    length = struct.unpack("!I", header)[0]
                    if not 0 < length <= MAX_CONTROL_BYTES:
                        return
                    body = self.rfile.read(length)
                    if len(body) != length:
                        return
                    document = json.loads(body, object_pairs_hook=_pairs)
                    result = adapter.inspect(document)
                except BaselineError as error:
                    result = {"schema_version": 1, "ok": False, "code": error.code}
                except (OSError, ValueError, TypeError, UnicodeError):
                    return
                encoded = json.dumps(result, sort_keys=True, separators=(",", ":")).encode()
                if len(encoded) <= 65536:
                    self.wfile.write(struct.pack("!I", len(encoded)) + encoded)
                    self.wfile.flush()
                # Exactly one request, no connection/session authority survives.

        return Handler

    def start(self):
        with self._mutex:
            if self._closed or self._servers:
                raise BaselineError("baseline_listener_unavailable", "listener lifetime cannot be reused")
            self._require(effects=True)
            proxy = IngressProxy(self.gate, port=self.service.target.loopback_port,
                                 hostnames=self.service.target.hostnames,
                                 require_authority=lambda: self._require(effects=True))
            # Revalidate installation and peer authority on every connection,
            # before any body can be forwarded to the fixed upstream.
            def ingress_peer(connection):
                self._require(effects=True)
                self.descriptors.authenticate_ingress(connection)

            def control_peer(connection):
                self._require()
                self.descriptors.authenticate_control(connection)

            try:
                self._servers.append(_BoundedServer(self.descriptors.control, self._control_handler(),
                                                    control_peer, limit=8))
                self._servers.append(_BoundedServer(self.descriptors.ingress, proxy.handler(), ingress_peer, limit=32))
                for server in self._servers:
                    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
                    thread.start()
                    self._threads.append(thread)
            except BaseException:
                self.close()
                raise

    def run_baseline(self, operation: OwnerJobOperation, *, confirm=False):
        """In-process only; a control frame cannot construct this operation."""
        if type(operation) is not OwnerJobOperation:
            raise BaselineError("baseline_admission_invalid", "genuine owner operation is required")
        self._require(effects=True)
        operation.require()
        return self.service.run(operation.request, operation, confirm=confirm)

    def close(self):
        with self._mutex:
            self._closed = True
            for server, thread in zip(self._servers, self._threads):
                if thread.is_alive():
                    server.shutdown()
            for server in self._servers:
                server.server_close()
            for thread in self._threads:
                thread.join(timeout=2)
            self._servers.clear()
            self._threads.clear()
