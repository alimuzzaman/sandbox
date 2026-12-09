#!/usr/bin/python3 -I
"""Egress table of Sandbox's own RexEnv instance (docs/decisions/0008-rexenv-namespace-egress.md).

Installed root-owned as /usr/local/libexec/sandbox-rexenv-fw by
tools/rexenv-helper/install-sandbox-rexenv.sh. Two verbs, root only:

  load    load table inet sandbox_rexenv into network namespace sandbox-rexenv
          (sandbox-rexenv-netns.service runs it before pasta starts)
  check   exit 1 unless the current table is loaded and its self_ips are the
          host's addresses now; sandbox-rexenv-pasta.service and
          sandbox-rexenv.service run it before they start

Why a table inside the namespace: plugin PHP reaches the outside only through
pasta, and pasta opens those connections as root, so host rules that match by
uid see root. Inside the namespace every packet is the instance's. The table
rejects every private, tailnet, link-local and metadata address, a list of
service ports on any address, and on the box's own public addresses
everything but 80 and 443. DNS to the installer's upstream resolver and
public HTTPS stay open (WordPress updates, licence checks).

Stdlib only.
"""
import ipaddress
import json
import os
import re
import subprocess
import sys
import time

NETNS = "sandbox-rexenv"
TABLE = "sandbox_rexenv"
RESOLV = "/etc/sandbox-rexenv/resolv.conf"
IP = "/usr/sbin/ip"
NFT = "/usr/sbin/nft"
# Service ports no instance process may open on any address: Docker's TCP API,
# MySQL, PostgreSQL, Redis, other RexEnv instances' databases, and the xSpeed
# Hub consoles and stacks that share xspeed-dev.
DENY_PORTS = ("2375-2376", "3306", "5432", "6379", "13306-13307", "18100-18199", "23000-23999")
# Private, tailnet (100.64.0.0/10), loopback, link-local and cloud metadata
# (169.254.0.0/16), documentation, benchmarking and multicast/reserved ranges.
# The Docker bridge gateway, where instance ports are published, is in
# 172.16.0.0/12.
DENY_NETS = ("0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16",
             "172.16.0.0/12", "192.0.0.0/24", "192.0.2.0/24", "192.168.0.0/16", "198.18.0.0/15",
             "224.0.0.0/3")
SELF_PORTS = ("80", "443")
# The last rule carries this comment; check() refuses a table without it, so a
# table from an older ruleset fails the start guard.
MARKER = "sandbox-rexenv-egress 1"
# At boot the host may get its address from DHCP after the netns unit starts.
ADDRESS_WAIT_SECONDS = 60


def die(msg, code=1):
    print(f"sandbox-rexenv-fw: {msg}", file=sys.stderr)
    sys.exit(code)


def self_ips(addr_json):
    """The host's own IPv4 addresses from `ip -4 -j addr show scope global`."""
    out = set()
    for link in json.loads(addr_json or "[]"):
        for addr in link.get("addr_info") or []:
            try:
                out.add(ipaddress.IPv4Address(addr.get("local")))
            except (ipaddress.AddressValueError, ValueError, TypeError):
                continue
    return [str(ip) for ip in sorted(out)]


def upstream_dns(text):
    """The first IPv4 nameserver in the namespace's resolv.conf, or None."""
    for line in (text or "").splitlines():
        match = re.fullmatch(r"\s*nameserver\s+(\S+)\s*", line)
        if match:
            try:
                return str(ipaddress.IPv4Address(match.group(1)))
            except ValueError:
                continue
    return None


def ruleset(ips, dns):
    """One nft transaction: replace the table whole, never half-loaded."""
    nets = ", ".join(DENY_NETS)
    lines = [
        f"table inet {TABLE}",
        f"delete table inet {TABLE}",
        f"table inet {TABLE} {{",
        "\tset self_ips { type ipv4_addr; }",
        "\tchain output {",
        "\t\ttype filter hook output priority filter; policy accept;",
        # The instance's own services (nginx, PHP-FPM, MariaDB, Mailpit) and
        # the replies on pasta's two forwards, which arrive on loopback.
        '\t\toifname "lo" accept',
        # Replies on connections that were let through. The table loads
        # before pasta starts, so no blocked connection can exist already.
        "\t\tct state established,related accept",
        "\t\tmeta nfproto ipv6 reject",
    ]
    if dns:
        lines += [f"\t\tip daddr {dns} udp dport 53 accept",
                  f"\t\tip daddr {dns} tcp dport 53 accept"]
    lines += [
        f"\t\ttcp dport {{ {', '.join(DENY_PORTS)} }} reject with tcp reset",
        f"\t\tip daddr {{ {nets} }} meta l4proto tcp reject with tcp reset",
        f"\t\tip daddr {{ {nets} }} reject",
        f"\t\tip daddr @self_ips tcp dport {{ {', '.join(SELF_PORTS)} }} accept",
        "\t\tip daddr @self_ips meta l4proto tcp reject with tcp reset",
        f'\t\tip daddr @self_ips reject comment "{MARKER}"',
        "\t}",
        "}",
    ]
    if ips:
        lines.append(f"add element inet {TABLE} self_ips {{ {', '.join(ips)} }}")
    return "\n".join(lines) + "\n"


def missing_from(listing):
    """What a loaded table listing lacks, compared with ruleset(); empty when complete.

    Only text nft prints back unchanged: it rewrites `meta nfproto ipv6 reject`
    as `reject with icmpv6 ...`, and the wording differs between versions.
    """
    wanted = ["hook output", *DENY_NETS, *DENY_PORTS,
              "@self_ips tcp dport { 80, 443 } accept", f'comment "{MARKER}"']
    return [item for item in wanted if item not in (listing or "")]


def loaded_self_ips(listing):
    """The elements of set self_ips in an `nft list table` listing."""
    match = re.search(r"set self_ips \{[^}]*?elements = \{([^}]*)\}", listing or "", re.S)
    if not match:
        return []
    found = set()
    for item in re.split(r"[\s,]+", match.group(1)):
        try:
            found.add(ipaddress.IPv4Address(item))
        except ValueError:
            continue
    return [str(ip) for ip in sorted(found)]


def host_ips():
    addrs = subprocess.run([IP, "-4", "-j", "addr", "show", "scope", "global"],
                           capture_output=True, text=True)
    if addrs.returncode != 0:
        die(f"ip addr failed: {addrs.stderr.strip()[:300]}")
    return self_ips(addrs.stdout)


def load():
    deadline = time.monotonic() + ADDRESS_WAIT_SECONDS
    ips = host_ips()
    while not ips and time.monotonic() < deadline:
        time.sleep(2)
        ips = host_ips()
    if not ips:
        die(f"the host has no global IPv4 address after {ADDRESS_WAIT_SECONDS}s; "
            "refusing to load a table without self_ips")
    try:
        with open(RESOLV) as handle:
            dns = upstream_dns(handle.read())
    except FileNotFoundError:
        dns = None
    result = subprocess.run([IP, "netns", "exec", NETNS, NFT, "-f", "-"], input=ruleset(ips, dns),
                            capture_output=True, text=True)
    if result.returncode != 0:
        die(f"nft in namespace {NETNS} failed: {result.stderr.strip()[:400]}")
    print(f"sandbox-rexenv-fw: table inet {TABLE} loaded in {NETNS} "
          f"(self_ips {', '.join(ips)}; dns {dns or 'none'})")


def check():
    result = subprocess.run([IP, "netns", "exec", NETNS, NFT, "list", "table", "inet", TABLE],
                            capture_output=True, text=True)
    missing = missing_from(result.stdout) if result.returncode == 0 else ["the table"]
    if missing:
        die(f"table inet {TABLE} in namespace {NETNS} lacks {', '.join(missing)} "
            "(systemctl restart sandbox-rexenv-netns.service)")
    # The box's own addresses are fixed at load; a new one would count as a
    # public address and be open on every port. Fail closed until a reload.
    loaded, current = loaded_self_ips(result.stdout), host_ips()
    if loaded != current:
        die(f"the host's addresses changed since the table loaded ({', '.join(loaded) or 'none'} "
            f"-> {', '.join(current) or 'none'}): systemctl restart sandbox-rexenv-netns.service")
    print(f"sandbox-rexenv-fw: ok (table inet {TABLE} loaded in {NETNS})")


def main(argv):
    if os.geteuid() != 0:
        die("run as root", 2)
    if argv == ["load"]:
        load()
    elif argv == ["check"]:
        check()
    else:
        die("usage: sandbox-rexenv-fw load|check", 2)


if __name__ == "__main__":
    main(sys.argv[1:])
