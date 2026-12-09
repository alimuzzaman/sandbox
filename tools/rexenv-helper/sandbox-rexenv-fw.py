#!/usr/bin/python3 -I
"""Egress table of Sandbox's own RexEnv instance (docs/decisions/0010-rexenv-namespace-egress.md).

Installed root-owned as /usr/local/libexec/sandbox-rexenv-fw by
tools/rexenv-helper/install-sandbox-rexenv.sh. Two verbs, root only:

  load    load table inet sandbox_rexenv into network namespace sandbox-rexenv
          (sandbox-rexenv-netns.service runs it before pasta starts)
  check   exit 1 unless the current table is loaded and its self_ips are the
          host's addresses now
  refresh load, then check; sandbox-rexenv-pasta.service and
          sandbox-rexenv.service run it before they start, so an address
          that changed since boot is picked up instead of refusing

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
NSENTER = "/usr/bin/nsenter"
# Every ip and nft call runs in the host's mount and network namespaces. The
# program also runs from sandbox-rexenv.service's ExecStartPre=+, which keeps
# the unit's NetworkNamespacePath= (plain `ip` would see pasta's address) and
# its mount namespace (the private /run has no /run/netns for `ip netns exec`).
# Checked under systemd 257.
IN_HOST = [NSENTER, "--mount=/proc/1/ns/mnt", "--net=/proc/1/ns/net", "--"]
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


def _normalise(networks):
    """Collapsed networks as nft prints them: a bare address for a /32."""
    collapsed = ipaddress.collapse_addresses(networks)
    return [str(net.network_address) if net.prefixlen == 32 else str(net) for net in collapsed]


def local_networks(route_json):
    """Every address the host treats as its own but loopback, from
    `ip -4 -j route show table local type local`: addresses of any scope and
    AnyIP prefixes, not only the global ones on interfaces."""
    out = []
    for route in json.loads(route_json or "[]"):
        try:
            net = ipaddress.IPv4Network(route.get("dst"), strict=False)
        except (ipaddress.AddressValueError, ValueError, TypeError):
            continue
        if not net.subnet_of(ipaddress.IPv4Network("127.0.0.0/8")):
            out.append(net)
    return out


def self_ips(route_json):
    """The host's own addresses that the 80/443 rule can match.

    Addresses inside DENY_NETS are left out: rule 6 refuses them before the
    self_ips rules, so they change nothing, and they churn. Docker and Sandbox
    stack bridges (10.201.N.1, 172.x.0.1) come and go with every stack, which
    would make `check` refuse after any stack change.
    """
    denied = [ipaddress.IPv4Network(net) for net in DENY_NETS]
    return _normalise([net for net in local_networks(route_json)
                       if not any(net.subnet_of(deny) for deny in denied)])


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
        "\tset self_ips { type ipv4_addr; flags interval; }",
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
    # One element per address or prefix, never merged (no auto-merge), so the
    # listing reads back as written; loaded_self_ips also parses ranges.
    if ips:
        lines.append(f"add element inet {TABLE} self_ips {{ {', '.join(ips)} }}")
    return "\n".join(lines) + "\n"


def _elements(text):
    return {item for item in re.split(r"[\s,]+", text) if item}


def missing_from(listing):
    """What a loaded table listing lacks, compared with ruleset(); empty when complete.

    Sets are compared element by element and the deny rules must come in
    order. Only text nft prints back unchanged is used: it rewrites
    `meta nfproto ipv6 reject` as `reject with icmpv6 ...`, and that wording
    differs between versions.
    """
    listing = listing or ""
    problems = [item for item in ("hook output", f'comment "{MARKER}"') if item not in listing]
    ports = re.search(r"tcp dport \{([^}]*)\} reject with tcp reset", listing)
    if not ports or _elements(ports.group(1)) != set(DENY_PORTS):
        problems.append("the denied ports " + ", ".join(DENY_PORTS))
    nets = list(re.finditer(r"ip daddr \{([^}]*)\}", listing))
    if len(nets) != 2 or any(_elements(m.group(1)) != set(DENY_NETS) for m in nets):
        problems.append("the denied ranges " + ", ".join(DENY_NETS))
    self_web = listing.find("ip daddr @self_ips tcp dport { 80, 443 } accept")
    if self_web < 0:
        problems.append("the 80/443 exception for the box's own addresses")
    elif ports and nets and not ports.start() < nets[0].start() < nets[-1].start() < self_web:
        problems.append("the rule order")
    return problems


def loaded_self_ips(listing):
    """The elements of set self_ips in an `nft list table` listing, normalised."""
    match = re.search(r"set self_ips \{[^}]*?elements = \{([^}]*)\}", listing or "", re.S)
    if not match:
        return []
    found = []
    for item in _elements(match.group(1)):
        try:
            if "-" in item:  # nft prints adjacent elements as a range: a.b.c.7-a.b.c.8
                first, last = (ipaddress.IPv4Address(end) for end in item.split("-", 1))
                found.extend(ipaddress.summarize_address_range(first, last))
            else:
                found.append(ipaddress.IPv4Network(item, strict=False))
        except ValueError:
            continue
    return _normalise(found)


def host_routes():
    """The host's local routing table as JSON, read in the host's network namespace."""
    routes = subprocess.run([*IN_HOST, IP, "-4", "-j", "route", "show",
                             "table", "local", "type", "local"], capture_output=True, text=True)
    if routes.returncode != 0:
        die(f"ip route failed: {routes.stderr.strip()[:300]}")
    return routes.stdout


def load():
    # Wait for the network, not for a public address: a host behind NAT has
    # only denied ones, and its self_ips is then rightly empty.
    deadline = time.monotonic() + ADDRESS_WAIT_SECONDS
    routes = host_routes()
    while not local_networks(routes) and time.monotonic() < deadline:
        time.sleep(2)
        routes = host_routes()
    if not local_networks(routes):
        die(f"the host has no IPv4 address but loopback after {ADDRESS_WAIT_SECONDS}s; "
            "refusing to load a table before the network is up")
    ips = self_ips(routes)
    try:
        with open(RESOLV) as handle:
            dns = upstream_dns(handle.read())
    except FileNotFoundError:
        dns = None
    result = subprocess.run([*IN_HOST, IP, "netns", "exec", NETNS, NFT, "-f", "-"], input=ruleset(ips, dns),
                            capture_output=True, text=True)
    if result.returncode != 0:
        die(f"nft in namespace {NETNS} failed: {result.stderr.strip()[:400]}")
    print(f"sandbox-rexenv-fw: table inet {TABLE} loaded in {NETNS} "
          f"(self_ips {', '.join(ips) or 'none'}; dns {dns or 'none'})")


def check():
    result = subprocess.run([*IN_HOST, IP, "netns", "exec", NETNS, NFT, "list", "table", "inet", TABLE],
                            capture_output=True, text=True)
    missing = missing_from(result.stdout) if result.returncode == 0 else ["the table"]
    if missing:
        die(f"table inet {TABLE} in namespace {NETNS} lacks {', '.join(missing)} "
            "(systemctl reload sandbox-rexenv-netns.service)")
    # The box's own addresses are fixed at load; a new one would count as a
    # public address and be open on every port. Fail closed until a reload.
    loaded, current = loaded_self_ips(result.stdout), self_ips(host_routes())
    if loaded != current:
        die(f"the host's addresses changed since the table loaded ({', '.join(loaded) or 'none'} "
            f"-> {', '.join(current) or 'none'}): systemctl reload sandbox-rexenv-netns.service")
    print(f"sandbox-rexenv-fw: ok (table inet {TABLE} loaded in {NETNS})")


def main(argv):
    if os.geteuid() != 0:
        die("run as root", 2)
    if argv == ["load"]:
        load()
    elif argv == ["check"]:
        check()
    elif argv == ["refresh"]:
        load()
        check()
    else:
        die("usage: sandbox-rexenv-fw load|check|refresh", 2)


if __name__ == "__main__":
    main(sys.argv[1:])
