"""The RexEnv namespace's egress table (docs/decisions/0010-rexenv-namespace-egress.md).

tools/rexenv-helper/sandbox-rexenv-fw.py builds the nft table that stops
plugin PHP in the sandbox-rexenv namespace from reaching private, tailnet,
link-local and metadata addresses, the listed service ports, and the box's own
addresses except 80 and 443. These tests check the ruleset text and the
installer wiring; tests/live_rexenv_acceptance.py checks the behaviour on a host.
"""

import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

TOOLS = Path(__file__).resolve().parents[1] / "tools" / "rexenv-helper"
FW = TOOLS / "sandbox-rexenv-fw.py"
INSTALLER = TOOLS / "install-sandbox-rexenv.sh"


def load_fw():
    spec = importlib.util.spec_from_file_location("sandbox_rexenv_fw", FW)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


fw = load_fw()

# `ip -4 -j route show table local type local` in the host's namespace.
ADDR_JSON = json.dumps([
    {"type": "local", "dst": "127.0.0.0/8", "dev": "lo", "scope": "host"},
    {"type": "local", "dst": "127.0.0.1", "dev": "lo", "scope": "host"},
    {"type": "local", "dst": "203.0.113.7", "dev": "eth0", "scope": "host"},
    {"type": "local", "dst": "172.17.0.1", "dev": "docker0", "scope": "host"},
    {"type": "local", "dst": "100.101.102.103", "dev": "tailscale0", "scope": "host"},
    {"type": "local", "dst": "not-an-ip"}, {},
])
# The same command without nsenter, from inside the namespace (pasta's address).
NAMESPACE_JSON = json.dumps([{"type": "local", "dst": "10.89.1.2", "dev": "eth0"}])


def rule_lines(text):
    return [line.strip() for line in text.splitlines()]


def index_of(lines, fragment):
    return next(i for i, line in enumerate(lines) if fragment in line)


class TestRuleset(unittest.TestCase):
    def setUp(self):
        self.text = fw.ruleset(fw.self_ips(ADDR_JSON), "198.51.100.53")
        self.lines = rule_lines(self.text)

    def test_replaces_the_table_in_one_transaction(self):
        self.assertEqual(self.lines[:3], ["table inet sandbox_rexenv", "delete table inet sandbox_rexenv",
                                          "table inet sandbox_rexenv {"])
        self.assertIn("type filter hook output priority filter; policy accept;", self.lines)

    def test_denies_private_tailnet_link_local_and_metadata_ranges(self):
        nets = next(line for line in self.lines if line.startswith("ip daddr {") and line.endswith("reject"))
        for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10",
                    "169.254.0.0/16", "127.0.0.0/8"):
            self.assertIn(net, nets)

    def test_order_lo_then_dns_then_denies_then_self_web(self):
        lo = index_of(self.lines, 'oifname "lo" accept')
        v6 = index_of(self.lines, "meta nfproto ipv6 reject")
        dns = index_of(self.lines, "ip daddr 198.51.100.53 udp dport 53 accept")
        ports = index_of(self.lines, "tcp dport { 2375-2376")
        nets = index_of(self.lines, "ip daddr { 0.0.0.0/8")
        self_web = index_of(self.lines, "ip daddr @self_ips tcp dport { 80, 443 } accept")
        self_rest = index_of(self.lines, "ip daddr @self_ips reject")
        self.assertLess(lo, v6)
        self.assertLess(v6, dns)
        self.assertLess(dns, ports)
        self.assertLess(ports, nets)
        # A private self address (docker0, tailscale0) is refused before the
        # 80/443 exception for the box's own addresses applies.
        self.assertLess(nets, self_web)
        self.assertLess(self_web, self_rest)
        self.assertIn("tcp dport 53 accept", self.lines[dns + 1])

    def test_sensitive_ports_are_refused_on_any_address(self):
        ports = next(line for line in self.lines if line.startswith("tcp dport {"))
        for port in ("2375-2376", "3306", "5432", "6379", "13306-13307", "18100-18199", "23000-23999"):
            self.assertIn(port, ports)
        self.assertNotRegex(ports, r"\b(53|80|443)\b")

    def test_self_ips_cover_any_scope_and_anyip_prefixes_but_not_denied_ranges(self):
        routes = json.dumps([{"dst": "127.0.0.0/8"}, {"dst": "198.51.100.0/24"},
                             {"dst": "198.51.100.9"}, {"dst": "203.0.113.5"}, {"dst": "192.0.2.53"}])
        # 192.0.2.53 (rexenv0) is inside 192.0.2.0/24, which rule 6 refuses first.
        self.assertEqual(fw.self_ips(routes), ["198.51.100.0/24", "203.0.113.5"])
        self.assertIn("flags interval; }", fw.ruleset(["203.0.113.5"], None))
        self.assertNotIn("auto-merge", fw.ruleset(["203.0.113.5"], None))

    def test_self_ips_leave_out_bridges_and_tailnet_addresses(self):
        self.assertEqual(fw.self_ips(ADDR_JSON), ["203.0.113.7"])
        self.assertTrue(self.text.rstrip().endswith("add element inet sandbox_rexenv self_ips { 203.0.113.7 }"))

    def test_a_stack_bridge_coming_or_going_does_not_change_self_ips(self):
        routes = json.loads(ADDR_JSON)
        with_bridge = json.dumps(routes + [{"type": "local", "dst": "10.201.31.1", "dev": "br-x"}])
        self.assertEqual(fw.self_ips(with_bridge), fw.self_ips(ADDR_JSON))

    def test_without_dns_there_is_no_port_53_exception(self):
        self.assertNotIn("dport 53", fw.ruleset(["203.0.113.7"], None))

    def test_a_loaded_listing_with_every_piece_passes_the_check(self):
        self.assertEqual(fw.missing_from(self.text), [])
        trimmed = self.text.replace("100.64.0.0/10, ", "")
        self.assertEqual(fw.missing_from(trimmed), ["the denied ranges " + ", ".join(fw.DENY_NETS)])
        # Whole elements, not substrings: 3306 alone must not pass as 13306-13307.
        no_3306 = self.text.replace("3306, ", "")
        self.assertEqual(fw.missing_from(no_3306), ["the denied ports " + ", ".join(fw.DENY_PORTS)])
        self.assertIn("hook output", fw.missing_from(""))

    def test_check_refuses_rules_out_of_order(self):
        lines = self.text.splitlines()
        web = next(i for i, line in enumerate(lines) if "@self_ips tcp dport { 80, 443 } accept" in line)
        ports = next(i for i, line in enumerate(lines) if line.strip().startswith("tcp dport {"))
        lines.insert(ports, lines.pop(web))
        self.assertEqual(fw.missing_from("\n".join(lines)), ["the rule order"])


LISTING = """table inet sandbox_rexenv {
\tset self_ips {
\t\ttype ipv4_addr
\t\telements = { 100.101.102.103, 172.17.0.1,
\t\t\t     203.0.113.7 }
\t}
}
"""


class TestCheck(unittest.TestCase):
    """check() refuses a stale or partial table, including when the host's addresses changed."""

    def listing(self):
        return fw.ruleset(fw.self_ips(ADDR_JSON), "198.51.100.53").replace(
            "set self_ips { type ipv4_addr; flags interval; }",
            "set self_ips {\n\t\ttype ipv4_addr\n\t\tflags interval\n\t\telements = { 203.0.113.7 }\n\t}")

    def run_check(self, listing, addr_json):
        def fake_run(argv, **_kwargs):
            if "list" in argv:
                self.assertEqual(argv[:len(fw.IN_HOST)], fw.IN_HOST)  # the host's /run/netns, not the unit's
                out = listing
            elif argv[:4] == ["/usr/bin/nsenter", "--mount=/proc/1/ns/mnt", "--net=/proc/1/ns/net", "--"]:
                out = addr_json
            else:  # what plain `ip` sees from sandbox-rexenv.service's ExecStartPre=+
                out = NAMESPACE_JSON
            return subprocess.CompletedProcess(argv, 0, out, "")
        with mock.patch.object(fw.subprocess, "run", side_effect=fake_run), \
                mock.patch("sys.stdout"), mock.patch("sys.stderr"):
            try:
                fw.check()
            except SystemExit as exc:
                return exc.code
        return 0

    def test_loaded_self_ips_reads_a_wrapped_element_list(self):
        self.assertEqual(fw.loaded_self_ips(LISTING), ["100.101.102.103", "172.17.0.1", "203.0.113.7"])
        self.assertEqual(fw.loaded_self_ips("table inet sandbox_rexenv {}"), [])

    def test_passes_when_the_table_and_addresses_match(self):
        self.assertEqual(self.run_check(self.listing(), ADDR_JSON), 0)

    def test_reads_the_host_addresses_even_inside_the_namespace(self):
        """ExecStartPre=+ keeps NetworkNamespacePath=; check must not compare pasta's address."""
        self.assertEqual(self.run_check(self.listing(), ADDR_JSON), 0)
        with mock.patch.object(fw, "IN_HOST", ["/nonexistent/nsenter", "--"]):
            self.assertEqual(self.run_check(self.listing(), ADDR_JSON), 1)

    def test_a_stack_bridge_change_after_load_does_not_fail_the_check(self):
        routes = json.loads(ADDR_JSON) + [{"type": "local", "dst": "10.201.31.1", "dev": "br-x"}]
        self.assertEqual(self.run_check(self.listing(), json.dumps(routes)), 0)

    def test_reads_ranges_nft_prints_for_adjacent_addresses(self):
        listing = ("set self_ips {\n\t\ttype ipv4_addr\n\t\tflags interval\n"
                   "\t\telements = { 198.51.100.0/24, 203.0.113.7-203.0.113.9 }\n\t}")
        self.assertEqual(fw.loaded_self_ips(listing),
                         ["198.51.100.0/24", "203.0.113.7", "203.0.113.8/31"])
        self.assertEqual(fw.loaded_self_ips(listing), fw.self_ips(json.dumps(
            [{"dst": "198.51.100.0/24"}, {"dst": "203.0.113.7"}, {"dst": "203.0.113.8"},
             {"dst": "203.0.113.9"}])))

    def test_fails_closed_when_the_host_address_changed(self):
        changed = ADDR_JSON.replace("203.0.113.7", "203.0.113.8")
        self.assertEqual(self.run_check(self.listing(), changed), 1)

    def test_fails_on_a_table_from_an_older_ruleset(self):
        old = self.listing().replace(f' comment "{fw.MARKER}"', "")
        self.assertEqual(self.run_check(old, ADDR_JSON), 1)


class TestUpstreamDns(unittest.TestCase):
    def test_first_ipv4_nameserver(self):
        text = "# comment\nnameserver 2001:db8::1\nnameserver 192.0.2.10\nnameserver 192.0.2.11\n"
        self.assertEqual(fw.upstream_dns(text), "192.0.2.10")

    def test_none_without_an_ipv4_nameserver(self):
        self.assertIsNone(fw.upstream_dns("nameserver ::1\nsearch example\n"))
        self.assertIsNone(fw.upstream_dns(""))


class TestCommand(unittest.TestCase):
    @unittest.skipIf(sys.platform == "win32", "posix only")
    def test_refuses_without_root_or_with_an_unknown_verb(self):
        result = subprocess.run([sys.executable, "-I", str(FW), "flush"],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 2)
        expected = "usage:" if os.geteuid() == 0 else "run as root"
        self.assertIn(expected, result.stderr)

    def test_refresh_loads_then_checks(self):
        calls = []
        with mock.patch.object(fw.os, "geteuid", return_value=0), \
                mock.patch.object(fw, "load", side_effect=lambda: calls.append("load")), \
                mock.patch.object(fw, "check", side_effect=lambda: calls.append("check")):
            fw.main(["refresh"])
        self.assertEqual(calls, ["load", "check"])

    def test_constants_match_the_installer(self):
        text = INSTALLER.read_text()
        self.assertIn(f"NETNS={fw.NETNS}\n", text)
        self.assertIn('write_file "$ETC_ROOT/resolv.conf"', text)
        self.assertEqual(fw.RESOLV, "/etc/sandbox-rexenv/resolv.conf")
        self.assertIn("ETC_ROOT=/etc/sandbox-rexenv\n", text)

    @unittest.skipUnless(shutil.which("nft"), "nft is not installed")
    def test_nft_parses_the_ruleset(self):
        result = subprocess.run(["nft", "-c", "-f", "-"], input=fw.ruleset(["203.0.113.7"], "192.0.2.10"),
                                capture_output=True, text=True, timeout=30)
        if result.returncode != 0 and re.search(r"Operation not permitted|cache initialization", result.stderr):
            self.skipTest("nft -c needs CAP_NET_ADMIN here")
        self.assertEqual(result.returncode, 0, result.stderr)


class TestInstallerWiring(unittest.TestCase):
    def setUp(self):
        self.text = INSTALLER.read_text()

    def unit(self, name):
        start = self.text.index(f'write_file "$UNIT_DIR/{name}"')
        return self.text[start:self.text.index('"\n', self.text.index("[Install]", start))]

    def test_netns_unit_loads_the_table_after_lo(self):
        unit = self.unit("sandbox-rexenv-netns.service")
        self.assertLess(unit.index("link set lo up"), unit.index("ExecStart=$FW_DEST load"))
        for line in ("Wants=network-online.target", "After=network-online.target",
                     "Restart=on-failure", "RestartSec=5"):
            self.assertIn(line, unit)

    def test_instance_service_has_a_filesystem_sandbox(self):
        unit = self.unit("sandbox-rexenv.service")
        for line in ("NoNewPrivileges=yes", "ProtectSystem=full", "ProtectHome=tmpfs",
                     "BindPaths=$BIND_ROOTS"):
            self.assertIn(f"\n{line}\n", unit)
        # KillMode=process children outlive a restart; a private /tmp would be deleted under them.
        self.assertNotIn("\nPrivateTmp=", unit)
        self.assertIn('[[ $path =~ ^/[A-Za-z0-9._/@+-]*$ ]]', self.text)
        self.assertIn('bind="$resolved $resolved:${root%/}"', self.text)
        # A private /run hides every host daemon's socket and survives their restarts.
        self.assertIn("\nTemporaryFileSystem=/run\nBindPaths=/run/sandbox-rexenv\n", unit)
        self.assertIn("\nInaccessiblePaths=$INACCESSIBLE\n", unit)
        self.assertNotIn("-/run/", self.text.split("INACCESSIBLE=", 1)[1].splitlines()[0])

    def test_socket_list_matches_the_helper(self):
        helper = (TOOLS / "sandbox-rexenv-helper.py").read_text()
        line = next(x for x in self.text.splitlines() if x.startswith("INACCESSIBLE="))
        listed = line.split("=", 1)[1].strip('"').split()
        for path in listed:
            self.assertIn(f'"{path}"', helper)

    def test_netns_unit_reloads_the_table_without_deleting_the_namespace(self):
        unit = self.unit("sandbox-rexenv-netns.service")
        self.assertIn("ExecReload=$FW_DEST load", unit)
        fw_text = FW.read_text()
        self.assertIn("systemctl reload sandbox-rexenv-netns.service", fw_text)
        self.assertNotIn("systemctl restart sandbox-rexenv-netns.service", fw_text)

    def test_pasta_keeps_forwards_on_the_namespace_loopback(self):
        self.assertIn('if "$PASTA" --host-lo-to-ns-lo --version >/dev/null 2>&1; then', self.text)
        self.assertIn("${PASTA_LO:+ $PASTA_LO}", self.unit("sandbox-rexenv-pasta.service"))
        self.assertIn('say "pasta accepts --host-lo-to-ns-lo', self.text)
        self.assertIn('say "pasta has no --host-lo-to-ns-lo', self.text)

    def test_kill_reads_the_cgroup_content_not_its_size_or_state(self):
        self.assertIn('grep -q . "$INSTANCE_CGROUP/cgroup.procs"', self.text)
        self.assertNotIn("! -s /sys/fs/cgroup", self.text)
        self.assertIn("|| instance_has_processes; then", self.text)
        self.assertNotIn("is-active --quiet sandbox-rexenv.service", self.text)

    def test_kill_waits_on_a_fixed_cgroup_path(self):
        # ControlGroup reads empty once SIGTERM ends the main process and the
        # unit goes inactive while its children still run (seen on xspeed-dev).
        self.assertNotIn("show -P ControlGroup", self.text)
        self.assertIn('SLICE=sandbox-rexenv.slice', self.text)
        self.assertIn(
            "INSTANCE_CGROUP=/sys/fs/cgroup/sandbox.slice/sandbox-rexenv.slice/sandbox-rexenv.service",
            self.text,
        )
        start = self.text.index("instance_has_processes() {")
        func = self.text[start:self.text.index("\n}\n", start) + 3]
        with tempfile.TemporaryDirectory() as tmp:
            procs = Path(tmp, "cgroup.procs")
            probe = f'INSTANCE_CGROUP={tmp}\n{func}instance_has_processes'
            procs.write_text("")
            self.assertNotEqual(subprocess.run(["bash", "-c", probe]).returncode, 0)
            procs.write_text("1234\n")
            self.assertEqual(subprocess.run(["bash", "-c", probe]).returncode, 0)
            procs.unlink()
            self.assertNotEqual(subprocess.run(["bash", "-c", probe]).returncode, 0)

    def test_start_all_waits_for_an_answer_not_the_socket_file(self):
        self.assertNotIn("[[ -S $CLI_SOCKET ]]", self.text)
        wait = self.text.index("for _ in $(seq 1 60); do rex_answers && break; sleep 1; done")
        self.assertLess(self.text.index("rex_answers() {"), wait)
        self.assertLess(self.text.index("run systemctl enable --now sandbox-rexenv.service"), wait)
        self.assertLess(wait, self.text.index("as_rex config set edge_http_port"))

    def test_pasta_refuses_to_start_without_the_table(self):
        unit = self.unit("sandbox-rexenv-pasta.service")
        self.assertIn("ExecStartPre=$FW_DEST refresh", unit)
        self.assertLess(unit.index("ExecStartPre="), unit.index("ExecStart=$PASTA"))
        pasta = next(line for line in unit.splitlines() if line.startswith("ExecStart=$PASTA"))
        for flag in ("-4", "-a $NS_ADDR", "-n 24", "-g $NS_GW", "--no-map-gw", "-D $UPSTREAM_DNS"):
            self.assertIn(f" {flag} ", pasta)
        self.assertIn("NS_ADDR=10.89.1.2 ", self.text)
        self.assertIn("NS_GW=10.89.1.1 ", self.text)

    def test_instance_service_checks_the_table_as_root(self):
        self.assertIn("ExecStartPre=+$FW_DEST refresh", self.unit("sandbox-rexenv.service"))

    def test_fw_is_installed_root_only_and_never_in_sudoers(self):
        self.assertIn('install -D -o root -g root -m 0755 "$HERE/sandbox-rexenv-fw.py" "$FW_DEST"', self.text)
        sudoers = next(line for line in self.text.splitlines() if line.startswith('line="$CONTROLLER'))
        self.assertNotIn("FW_DEST", sudoers)
        self.assertIn('"$HELPER_DEST" "$FW_DEST"', self.text)  # uninstall removes it

    def test_rerun_loads_the_table_before_restarting_pasta(self):
        load = self.text.index('run "$FW_DEST" load')
        install = self.text.index('"$HERE/sandbox-rexenv-fw.py" "$FW_DEST"')
        restart = self.text.index("run systemctl restart sandbox-rexenv-pasta.service")
        self.assertLess(install, load)
        self.assertLess(load, restart)

    def test_rerun_stops_instance_processes_before_pasta_restarts(self):
        kill = self.text.index("run systemctl kill --signal=SIGTERM sandbox-rexenv.service")
        load = self.text.index('run "$FW_DEST" load')
        restart = self.text.index("run systemctl restart sandbox-rexenv-pasta.service")
        start = self.text.index("run systemctl enable --now sandbox-rexenv.service")
        self.assertLess(load, kill)
        self.assertLess(kill, restart)
        self.assertLess(restart, start)

    def test_upstream_dns_is_ipv4_and_not_loopback(self):
        self.assertIn('$2 ~ /^[0-9.]+$/ && $2 !~ /^127\\./', self.text)
        self.assertIn("nft:nftables", self.text)


if __name__ == "__main__":
    unittest.main()
