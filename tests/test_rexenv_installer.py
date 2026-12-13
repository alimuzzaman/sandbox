"""The RexEnv instance installer changes nothing without --apply.

tools/rexenv-helper/install-sandbox-rexenv.sh is run for real only with the
owner's go-ahead (docs/research/rexenv-runtime.md, slice 0). Here it runs as a
dry run, which must print its plan and write nothing.
"""

import getpass
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / "tools" / "rexenv-helper" / "install-sandbox-rexenv.sh"


@unittest.skipUnless(platform.system() == "Linux", "installer is Linux only")
class TestInstallerDryRun(unittest.TestCase):
    def dry_run(self, *extra):
        with tempfile.TemporaryDirectory() as directory:
            deb = Path(directory, "rexenv.deb")
            deb.write_bytes(b"not really a package")
            root = Path(directory, "sandbox-home")
            root.mkdir()
            before = sorted(os.listdir(directory))
            result = subprocess.run(
                ["bash", str(SCRIPT), "--deb", str(deb),
                 "--deb-sha256", hashlib.sha256(deb.read_bytes()).hexdigest(),
                 "--controller-user", getpass.getuser(), "--allowed-root", str(root), *extra],
                capture_output=True, text=True, timeout=60)
            self.assertEqual(sorted(os.listdir(directory)), before)
            self.assertEqual(os.listdir(root), [])
        return result

    def test_plan_names_every_piece_and_changes_nothing(self):
        result = self.dry_run()
        self.assertEqual(result.returncode, 0, result.stderr)
        out = result.stdout
        self.assertIn("dry run: nothing changed", out)
        for expected in ("would write /etc/systemd/system/sandbox-rexenv.slice",
                         "would write /etc/systemd/system/sandbox-rexenv-pasta.service",
                         "would write /etc/systemd/system/sandbox-rexenv.service",
                         "would write /etc/sandbox-rexenv/helper.json",
                         "would write /etc/sudoers.d/sandbox-rexenv",
                         "NOPASSWD: /usr/local/libexec/sandbox-rexenv-helper",
                         "sandbox-rexenv-fw.py /usr/local/libexec/sandbox-rexenv-fw",
                         "would run: /usr/local/libexec/sandbox-rexenv-fw load"):
            self.assertIn(expected, out)
        self.assertIn("config set edge_http_port 28180", out)
        self.assertIn("config set edge_https_port 28543", out)
        self.assertNotIn("rexenv-headless", out)
        self.assertNotIn("rexenv-edge", out)

    def test_wrong_package_hash_is_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            deb = Path(directory, "rexenv.deb")
            deb.write_bytes(b"x")
            result = subprocess.run(
                ["bash", str(SCRIPT), "--deb", str(deb), "--deb-sha256", "0" * 64,
                 "--controller-user", getpass.getuser(), "--allowed-root", directory],
                capture_output=True, text=True, timeout=60)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("does not match", result.stderr)

    def test_allowed_root_that_cannot_go_into_bindpaths_is_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            deb = Path(directory, "rexenv.deb")
            deb.write_bytes(b"x")
            root = Path(directory, "has space")
            root.mkdir()
            result = subprocess.run(
                ["bash", str(SCRIPT), "--deb", str(deb),
                 "--deb-sha256", hashlib.sha256(b"x").hexdigest(),
                 "--controller-user", getpass.getuser(), "--allowed-root", str(root)],
                capture_output=True, text=True, timeout=60)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("may hold only", result.stderr)

    def test_uninstall_dry_run_keeps_data_unless_purged(self):
        result = subprocess.run(["bash", str(SCRIPT), "--uninstall"],
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("kept /var/lib/sandbox-rexenv", result.stdout)
        self.assertNotIn("rm -rf /var/lib/sandbox-rexenv", result.stdout)


    def test_purge_dry_run_removes_the_traversal_acls(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory, "sandbox-home")
            result = subprocess.run(
                ["bash", str(SCRIPT), "--uninstall", "--purge", "--allowed-root", str(root)],
                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"setfacl -x g:sandbox-rex {root}", result.stdout)
        self.assertIn(f"setfacl -x g:sandbox-rex {Path(directory)}", result.stdout)
        self.assertIn("rm -rf /var/lib/sandbox-rexenv", result.stdout)
        self.assertNotIn("kept /var/lib/sandbox-rexenv", result.stdout)


def helper_json_program():
    lines = SCRIPT.read_text().splitlines()
    start = next(i for i, line in enumerate(lines) if line.endswith("<<'HELPER_JSON'"))
    end = lines.index("HELPER_JSON", start)
    return "\n".join(lines[start + 1:end]) + "\n"


def first_upstream_dns_function():
    text = SCRIPT.read_text()
    start = text.index("first_upstream_dns() {")
    return text[start:text.index("\n}\n", start) + 3]


class TestUpstreamDns(unittest.TestCase):
    """Under set -euo pipefail, two files that both name a server must not end the installer (exit 141)."""

    def pick(self, *contents):
        with tempfile.TemporaryDirectory() as directory:
            files = []
            for index, content in enumerate(contents):
                path = Path(directory, f"resolv{index}.conf")
                path.write_text(content)
                files.append(str(path))
            script = ("set -euo pipefail\n" + first_upstream_dns_function()
                      + 'value=$(first_upstream_dns "$@")\necho "picked=${value:-none}"\n')
            return subprocess.run(["bash", "-c", script, "bash", *files, "/nonexistent/resolv.conf"],
                                  capture_output=True, text=True, timeout=30)

    def test_both_files_with_a_server_take_the_first(self):
        many = "".join(f"nameserver 192.0.2.{i}\n" for i in range(1, 200))
        result = self.pick(many, "nameserver 198.51.100.1\n" * 5000)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "picked=192.0.2.1")

    def test_loopback_and_ipv6_are_skipped_for_the_next_file(self):
        result = self.pick("nameserver 127.0.0.53\nnameserver ::1\n", "nameserver 203.0.113.9\n")
        self.assertEqual(result.stdout.strip(), "picked=203.0.113.9")

    def test_none_found_falls_through_quietly(self):
        result = self.pick("search example\n")
        self.assertEqual((result.returncode, result.stdout.strip()), (0, "picked=none"))
        self.assertNotIn("| head -n 1", SCRIPT.read_text().split("first_upstream_dns() {", 1)[1][:600])


class TestInstallerText(unittest.TestCase):
    def test_helper_json_is_serialised_not_interpolated(self):
        text = SCRIPT.read_text()
        self.assertNotIn("roots_json", text)
        self.assertIn('write_file "$ETC_ROOT/helper.json" 0644 "$helper_json"', text)
        odd_user = 'ctl"user\\x'
        odd_roots = ['/srv/a "quoted" root', "/srv/back\\slash", "/srv/new\nline", "/srv/\u00e9"]
        result = subprocess.run(
            [sys.executable, "-I", "-", "sandbox-rex", "/var/lib/sandbox-rexenv",
             "/opt/sandbox-rexenv/current/usr/bin/rex", "sandbox-rexenv", "sandbox-rexenv.slice",
             "/etc/sandbox-rexenv/resolv.conf", odd_user, "/opt/sandbox-rexenv", "0123456789abcdef",
             "28180", "28543", "28088", "28025", *odd_roots],
            input=helper_json_program(), capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        config = json.loads(result.stdout)
        self.assertEqual(config["controller_user"], odd_user)
        self.assertEqual(config["allowed_roots"], odd_roots)
        self.assertEqual(config["user"], "sandbox-rex")
        self.assertEqual(config["group"], "sandbox-rex")
        self.assertEqual(config["tool_roots"], ["/opt/sandbox-rexenv"])
        self.assertEqual(config["edge_ports"], {"http": 28180, "https": 28543})
        self.assertEqual(config["forwards"], {"http": 28088, "mail_api": 28025})
        for key in ("user", "group", "home", "rex", "netns", "slice", "resolv_conf",
                    "controller_user", "allowed_roots"):
            self.assertIn(key, config)

    def test_uninstall_help_says_what_is_kept_without_purge(self):
        result = subprocess.run(["bash", str(SCRIPT), "--help"],
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        help_text = result.stdout
        self.assertIn("traversal ACLs", help_text)
        self.assertIn("membership", help_text)
        self.assertIn("--purge", help_text)
        self.assertTrue(help_text.rstrip().endswith("is gone)."), help_text)

    def test_namespace_cannot_reach_the_host_loopback(self):
        text = SCRIPT.read_text()
        pasta = next(line for line in text.splitlines() if "ExecStart=$PASTA" in line)
        for flag in ("--no-map-gw", "-T none", "-U none", "-u none",
                     "-t 127.0.0.1/$HTTP_FORWARD:18088", "-t 127.0.0.1/$MAIL_FORWARD:18025"):
            self.assertIn(flag, pasta)

    def test_service_hides_host_units_and_runs_in_the_slice(self):
        text = SCRIPT.read_text()
        for line in ("TemporaryFileSystem=/etc/systemd/system:ro", "KillMode=process",
                     "NetworkNamespacePath=/run/netns/$NETNS", "Slice=$SLICE",
                     "MemoryMax=$MEMORY_MAX", "User=$USER_NAME",
                     "ExecStart=$REXENV --headless", "$ETC_ROOT/etc-rexenv:/etc/rexenv",
                     "config set app_update_auto_check false"):
            self.assertIn(line, text)

    def test_service_hides_the_users_systemd_units(self):
        """RexEnv headless hands DNS to ~/.config/systemd/user/rexenv-dns.service
        when it finds it; the unit has no user bus, so it logs bus errors."""
        text = SCRIPT.read_text()
        start = text.index('write_file "$UNIT_DIR/sandbox-rexenv.service"')
        unit = text[start:]
        unit = unit[:unit.index("[Install]")]
        self.assertIn("Environment=HOME=$DATA_ROOT ", unit)
        self.assertIn("TemporaryFileSystem=$DATA_ROOT/.config/systemd:ro", unit)
        self.assertNotIn("XDG_CONFIG_HOME", unit)
        self.assertIn('run runuser -u "$USER_NAME" -- mkdir -p -m 0700 '
                      '"$DATA_ROOT/.config/systemd"', text[:start])

    def test_root_never_creates_paths_inside_the_data_root(self):
        """$DATA_ROOT is writable by the service user and plugin code, so a
        root install -d below it would follow a planted symlink."""
        for line in SCRIPT.read_text().splitlines():
            if "install -d" in line:
                self.assertNotIn("$DATA_ROOT/", line)


# Values the installer sets before it writes the units; any non-empty ones do.
UNIT_VARIABLES = {"UNIT_DIR": "/etc/systemd/system", "SLICE": "sandbox-rexenv.slice",
                  "USER_NAME": "sandbox-rex", "DATA_ROOT": "/var/lib/sandbox-rexenv",
                  "NETNS": "sandbox-rexenv", "REXENV": "/opt/sandbox-rexenv/rexenv",
                  "ETC_ROOT": "/etc/sandbox-rexenv", "BIND_ROOTS": "/home/alim/sandbox",
                  "FW_DEST": "/usr/local/libexec/sandbox-rexenv-fw",
                  "INACCESSIBLE": "-/var/lib/tailscale", "PASTA": "/usr/bin/pasta",
                  "PASTA_LO": "--host-lo-to-ns-lo", "UPSTREAM_DNS": "192.0.2.53",
                  "NS_ADDR": "10.0.2.15", "NS_GW": "10.0.2.2",
                  "EDGE_HTTP": "28180", "EDGE_HTTPS": "28543",
                  "HTTP_FORWARD": "28088", "MAIL_FORWARD": "28025",
                  "MEMORY_HIGH": "3G", "MEMORY_MAX": "4G", "TASKS_MAX": "4096"}


def rendered_units() -> dict[str, str]:
    """Each systemd unit exactly as the installer's write_file receives it.

    Runs every ``write_file ... "[Unit]...`` command through bash with a
    write_file that prints its content, so a stray double quote that ends the
    unit text early shows up here as it did on a host (2026-12-10).
    """
    lines = SCRIPT.read_text().splitlines()
    units = {}
    for start, line in enumerate(lines):
        if not (line.startswith("write_file ") and line.endswith('"[Unit]')):
            continue
        end = next(index for index in range(start + 1, len(lines))
                   if lines[index].endswith('"') and not lines[index].endswith('\\"'))
        command = "\n".join(lines[start:end + 1])
        name = line.split()[1].strip('"').rsplit("/", 1)[-1]
        # set -u: a variable missing above would render an empty path.
        script = ("set -u\nwrite_file() { [ $# -eq 3 ] || { echo \"write_file got $# arguments\" >&2; exit 3; }; "
                  "printf '%s' \"$3\"; }\n" + command + "\n")
        result = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30,
                                env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), **UNIT_VARIABLES})
        units[name] = (result.returncode, result.stdout, result.stderr)
    return units


class TestRenderedUnits(unittest.TestCase):
    SECTIONS = {"[Unit]", "[Service]", "[Install]", "[Slice]"}

    def test_every_unit_renders_whole(self):
        units = rendered_units()
        self.assertEqual(sorted(units), ["$SLICE", "sandbox-rexenv-netns.service",
                                         "sandbox-rexenv-pasta.service", "sandbox-rexenv.service"])
        for name, (code, text, error) in units.items():
            with self.subTest(unit=name):
                self.assertEqual(code, 0, error)
                for line in text.splitlines():
                    if not line or line.startswith(("#", ";")):
                        continue
                    self.assertTrue(line in self.SECTIONS or
                                    re.fullmatch(r"[A-Z][A-Za-z0-9]*=.*", line), line)
                if "[Service]" in text:
                    self.assertIn("\nExecStart=", text)
                    self.assertTrue(text.rstrip().endswith("WantedBy=multi-user.target"), text[-200:])
                verify = shutil.which("systemd-analyze")
                if verify:
                    with tempfile.TemporaryDirectory() as directory:
                        path = Path(directory) / name
                        path.write_text(text)
                        checked = subprocess.run([verify, "verify", "--man=no", str(path)],
                                                 capture_output=True, text=True, timeout=60)
                    self.assertNotIn("bad unit file setting", checked.stderr.lower())

    def test_write_file_refuses_a_split_content_argument(self):
        text = SCRIPT.read_text()
        self.assertIn('[[ $# -eq 3 ]] || die "write_file', text[text.index("write_file() {"):][:400])

    def test_the_service_keeps_its_start_command_and_hidden_units(self):
        code, text, error = rendered_units()["sandbox-rexenv.service"]
        self.assertEqual(code, 0, error)
        self.assertIn("\nExecStart=", text)
        self.assertIn("\nTemporaryFileSystem=/var/lib/sandbox-rexenv/.config/systemd:ro\n", text)


if __name__ == "__main__":
    unittest.main()
