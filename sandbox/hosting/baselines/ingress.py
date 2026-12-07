"""Fixed upstream proxy that retains gate authority for a whole HTTP request.

The authenticated host service owns listener provisioning and passes only its
recorded loopback port and hostname set. No HTTP path selects a control method,
upstream, socket or host file. Credentials and bodies are never logged.
"""
from __future__ import annotations

import http.client
from http.server import BaseHTTPRequestHandler
import re
import tempfile
import time

from . import BaselineError
from .gate import BaselineGate

MAX_BODY = 64 << 20
MAX_RESPONSE = 256 << 20
REQUEST_DEADLINE = 120
_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"})
_HOP = frozenset({"connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
                  "te", "trailer", "transfer-encoding", "upgrade", "expect"})


class IngressRefusal(ValueError):
    pass


class IngressProxy:
    def __init__(self, gate: BaselineGate, *, port: int, hostnames: tuple[str, ...], require_authority=None):
        if (type(port) is not int or not 1024 <= port <= 65535
                or type(hostnames) is not tuple or not hostnames
                or len(set(hostnames)) != len(hostnames)
                or any(not isinstance(host, str) or len(host) > 253
                       or not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", host)
                       for host in hostnames)):
            raise BaselineError("baseline_ingress_invalid", "invalid recorded ingress destination")
        self.gate, self.port, self.hostnames = gate, port, frozenset(hostnames)
        if require_authority is not None and not callable(require_authority):
            raise BaselineError("baseline_ingress_invalid", "invalid installed ingress authority")
        self.require_authority = require_authority

    def handler(self):
        proxy = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"
            server_version = "Sandbox"
            sys_version = ""

            def log_message(self, *_arguments):
                # URL queries, cookies and explicit login output are private.
                pass

            def handle_expect_100(self):
                self.reject(417)
                return False

            def reject(self, code):
                self.close_connection = True
                try:
                    self.send_response(code)
                    self.send_header("Content-Length", "0")
                    self.send_header("Connection", "close")
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                except OSError:
                    pass

            def do_GET(self):
                self.forward()

            do_HEAD = do_GET
            do_POST = do_GET
            do_PUT = do_GET
            do_PATCH = do_GET
            do_DELETE = do_GET
            do_OPTIONS = do_GET

            def forward(self):
                self.close_connection = True
                started_response = False
                upstream = None
                try:
                    if proxy.require_authority is not None:
                        proxy.require_authority()
                    headers, length, chunked = self.checked_request()
                    # The reservation precedes body buffering AND upstream
                    # connection/dispatch, and survives all response streaming.
                    with proxy.gate.ingress_request():
                        try:
                            deadline = time.monotonic() + REQUEST_DEADLINE
                            with tempfile.TemporaryFile() as body:
                                size = self.read_body(body, length, chunked, deadline)
                                body.seek(0)
                                self.remaining(deadline)
                                upstream = http.client.HTTPConnection("127.0.0.1", proxy.port, timeout=30)
                                upstream.putrequest(self.command, self.path,
                                                    skip_host=True, skip_accept_encoding=True)
                                for name, value in headers:
                                    upstream.putheader(name, value)
                                upstream.putheader("Content-Length", str(size))
                                upstream.putheader("Connection", "close")
                                upstream.endheaders()
                                while True:
                                    self.remaining(deadline)
                                    block = body.read(65536)
                                    if not block:
                                        break
                                    upstream.send(block)
                                response = upstream.getresponse()
                                try:
                                    if response.status == 101:
                                        raise IngressRefusal("protocol upgrades are unsupported")
                                    self.send_response_only(response.status)
                                    ignored = set(_HOP) | {"content-length"}
                                    for value in response.headers.get_all("Connection", []):
                                        ignored.update(part.strip().lower() for part in value.split(","))
                                    for name, value in response.getheaders():
                                        if (name.lower() not in ignored
                                                and "\r" not in value and "\n" not in value):
                                            self.send_header(name, value)
                                    self.send_header("Connection", "close")
                                    self.end_headers()
                                    started_response = True
                                    total = 0
                                    if self.command != "HEAD":
                                        while True:
                                            self.remaining(deadline)
                                            block = response.read(65536)
                                            if not block:
                                                break
                                            total += len(block)
                                            if total > MAX_RESPONSE:
                                                raise IngressRefusal("response exceeds its limit")
                                            self.wfile.write(block)
                                    self.wfile.flush()
                                finally:
                                    response.close()
                        finally:
                            # Closing the upstream is part of the reservation,
                            # including every body/response/error path.
                            if upstream is not None:
                                upstream.close()
                except BaselineError:
                    if not started_response:
                        self.reject(503)
                except IngressRefusal:
                    if not started_response:
                        self.reject(400)
                except (OSError, ValueError, http.client.HTTPException):
                    if not started_response:
                        self.reject(502)

            def checked_request(self):
                if (self.command not in _METHODS or self.request_version not in {"HTTP/1.0", "HTTP/1.1"}
                        or not self.path.startswith("/") or self.path.startswith("//")
                        or "#" in self.path or any(ord(char) < 33 or ord(char) == 127 for char in self.path)):
                    raise IngressRefusal("unsupported request target")
                fields = list(self.headers.raw_items())
                if (len(fields) > 100 or sum(len(name) + len(value) for name, value in fields) > 32768
                        or any(len(value) > 8192 or "\r" in value or "\n" in value
                               or not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", name)
                               for name, value in fields)):
                    raise IngressRefusal("unsupported request headers")
                hosts = self.headers.get_all("Host", [])
                if len(hosts) != 1:
                    raise IngressRefusal("one host is required")
                authority = hosts[0].lower()
                if (not re.fullmatch(r"[a-z0-9.-]+(?::(?:80|443))?", authority)
                        or authority.split(":")[0] not in proxy.hostnames):
                    raise IngressRefusal("host is outside this target")
                if self.headers.get_all("Upgrade") or self.headers.get_all("Expect"):
                    raise IngressRefusal("upgrades and expectations are unsupported")
                lengths = self.headers.get_all("Content-Length", [])
                encodings = self.headers.get_all("Transfer-Encoding", [])
                if (len(lengths) > 1 or len(encodings) > 1 or (lengths and encodings)
                        or (encodings and encodings[0].lower() != "chunked")):
                    raise IngressRefusal("ambiguous request framing")
                length = 0
                if lengths:
                    if not re.fullmatch(r"[0-9]{1,10}", lengths[0]):
                        raise IngressRefusal("invalid request length")
                    length = int(lengths[0])
                    if length > MAX_BODY:
                        raise IngressRefusal("request body exceeds its limit")
                ignored = set(_HOP) | {"content-length", "host", "forwarded"}
                for value in self.headers.get_all("Connection", []):
                    tokens = {part.strip().lower() for part in value.split(",")}
                    if "upgrade" in tokens:
                        raise IngressRefusal("protocol upgrades are unsupported")
                    ignored.update(tokens)
                proto = self.headers.get_all("X-Forwarded-Proto", [])
                if len(proto) != 1 or proto[0] not in {"http", "https"}:
                    raise IngressRefusal("trusted front-door protocol is required")
                result = [(name, value) for name, value in fields
                          if name.lower() not in ignored
                          and not name.lower().startswith(("x-forwarded-", "x-sandbox-"))]
                result.extend((("Host", authority.split(":")[0]), ("X-Forwarded-Proto", proto[0])))
                return result, length, bool(encodings)

            def remaining(self, deadline):
                if proxy.require_authority is not None:
                    proxy.require_authority()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("ingress deadline exceeded")
                self.connection.settimeout(min(30, remaining))

            def exact(self, length, deadline):
                self.remaining(deadline)
                block = self.rfile.read(length)
                if len(block) != length:
                    raise IngressRefusal("request body ended early")
                return block

            def read_body(self, output, length, chunked, deadline):
                total = 0
                if chunked:
                    chunks = 0
                    while True:
                        self.remaining(deadline)
                        line = self.rfile.readline(20)
                        if not re.fullmatch(rb"[0-9A-Fa-f]{1,8}\r\n", line):
                            raise IngressRefusal("unsupported chunk framing")
                        size = int(line[:-2], 16)
                        if not size:
                            if self.exact(2, deadline) != b"\r\n":
                                raise IngressRefusal("request trailers are unsupported")
                            return total
                        chunks += 1
                        if chunks > 100000 or size > MAX_BODY - total:
                            raise IngressRefusal("chunked body exceeds its limit")
                        remaining = size
                        while remaining:
                            block = self.exact(min(remaining, 65536), deadline)
                            output.write(block)
                            remaining -= len(block)
                            total += len(block)
                        if self.exact(2, deadline) != b"\r\n":
                            raise IngressRefusal("invalid chunk terminator")
                while total < length:
                    block = self.exact(min(length - total, 65536), deadline)
                    output.write(block)
                    total += len(block)
                return total

        return Handler
