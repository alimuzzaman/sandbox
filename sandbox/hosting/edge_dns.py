"""Reach a new hostname although this machine still remembers that it does not exist.

A resolver that was asked before a DNS record existed keeps the answer "no such name"
for the zone's negative TTL, often 30 minutes. That is longer than an apply waits, so a
good new site was rolled back. When the local lookup says "no such name", this opener
asks two public resolvers over HTTPS and connects to the address they give. TLS is still
verified for the hostname, so a wrong address cannot pass.
"""
from __future__ import annotations

import ipaddress
import json
import socket
import sys
import urllib.error
import urllib.parse
import urllib.request

from sandbox.hosting.zone_coverage.targets import _PinnedHTTPSHandler

# By address, because the local resolver is the one that cannot be trusted here.
OUTSIDE_RESOLVERS = ("https://1.1.1.1/dns-query", "https://8.8.8.8/resolve")
_MAX_ANSWER_BYTES = 64 * 1024
_MAX_ADDRESSES = 2


def _name_unknown(error: urllib.error.URLError) -> bool:
    reason = error.reason
    return isinstance(reason, socket.gaierror) and reason.errno in {
        socket.EAI_NONAME, getattr(socket, "EAI_NODATA", socket.EAI_NONAME)}


def _ask(resolver: str, hostname: str) -> dict:
    request = urllib.request.Request(
        f"{resolver}?{urllib.parse.urlencode({'name': hostname, 'type': 'A'})}",
        headers={"Accept": "application/dns-json"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(request, timeout=5) as response:
        return json.loads(response.read(_MAX_ANSWER_BYTES))


def outside_addresses(hostname: str) -> list[str]:
    """The public IPv4 addresses an outside resolver gives for ``hostname``, or none."""
    for resolver in OUTSIDE_RESOLVERS:
        try:
            answers = _ask(resolver, hostname).get("Answer") or []
            found = [row["data"] for row in answers if row.get("type") == 1
                     and ipaddress.IPv4Address(row["data"]).is_global]
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            continue
        if found:
            return found[:_MAX_ADDRESSES]
    return []


def _open_at(address: str, handlers: tuple, request, timeout):
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}), *handlers, _PinnedHTTPSHandler(address)
    ).open(request, timeout=timeout)


class OutsideDnsOpener:
    """``opener``, plus one more try through an outside resolver for an unknown name."""

    def __init__(self, opener, *handlers) -> None:
        self._opener, self._handlers = opener, handlers
        self._noted: set[str] = set()

    def open(self, request, timeout=None):
        try:
            return self._opener.open(request, timeout=timeout)
        except urllib.error.URLError as exc:
            # Behind a proxy the proxy resolves the name; do not go around it.
            if not _name_unknown(exc) or urllib.request.getproxies().get("https"):
                raise
            hostname = urllib.parse.urlsplit(request.full_url).hostname or ""
            addresses = outside_addresses(hostname)
            if not addresses:
                raise
        if hostname not in self._noted:
            self._noted.add(hostname)
            print(f"note: this machine still has no DNS answer for {hostname}; checking the "
                  "address a public resolver gives", file=sys.stderr)
        for address in addresses[:-1]:
            try:
                return _open_at(address, self._handlers, request, timeout)
            except urllib.error.HTTPError:
                raise
            except OSError:
                continue
        return _open_at(addresses[-1], self._handlers, request, timeout)
