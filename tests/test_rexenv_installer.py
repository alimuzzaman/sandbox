"""The RexEnv instance installer changes nothing without --apply.

tools/rexenv-helper/install-sandbox-rexenv.sh is run for real only with the
owner's go-ahead (docs/research/rexenv-runtime.md, slice 0). Here it runs as a
dry run, which must print its plan and write nothing.
"""

import getpass
import hashlib
import os
from pathlib import Path
import platform
import subprocess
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
                         "NOPASSWD: /usr/local/libexec/sandbox-rexenv-helper"):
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

    def test_uninstall_dry_run_keeps_data_unless_purged(self):
        result = subprocess.run(["bash", str(SCRIPT), "--uninstall"],
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("kept /var/lib/sandbox-rexenv", result.stdout)
        self.assertNotIn("rm -rf /var/lib/sandbox-rexenv", result.stdout)


class TestInstallerText(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()
