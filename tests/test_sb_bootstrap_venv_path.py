"""The shell bootstrap picks a supported Python once and finds the repo-local venv."""

import hashlib
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

from tests.subprocess_support import run_test_process

REPO = Path(__file__).resolve().parent.parent

# Answers the version probe (`-S -c ...`) with an exit code, as a real one does,
# and records each start.
FAKE_PYTHON = """#!/bin/sh
echo "NAME $1" >> "$PROBES"
if [ "$1" = "-S" ]; then exit PROBE_EXIT; fi
echo "NAME $*"
"""


def _fake_python(path, name, probe_exit):
    path.write_text(FAKE_PYTHON.replace("NAME", name).replace("PROBE_EXIT", str(probe_exit)))
    path.chmod(0o755)


class BootstrapVenvPathTests(unittest.TestCase):
    def test_venv_is_resolved_against_script_directory(self):
        with tempfile.TemporaryDirectory() as repo, tempfile.TemporaryDirectory() as cwd:
            entry = Path(repo) / "sb"
            shutil.copyfile(REPO / "sb", entry)
            entry.chmod(0o755)
            python = Path(repo) / ".cli-venv" / "bin" / "python"
            python.parent.mkdir(parents=True)
            _fake_python(python, "venv-python", 0)
            empty_bin = Path(cwd) / "bin"
            empty_bin.mkdir()
            # An old system python3 on PATH, as on stock macOS.
            old = empty_bin / "python3"
            _fake_python(old, "old-python", 1)
            for tool in ("sh", "dirname", "pwd", "cat"):
                found = shutil.which(tool, path="/usr/bin:/bin")
                if found:
                    os.symlink(found, empty_bin / tool)
            result = run_test_process(
                [str(entry), "--version"], cwd=cwd,
                env={"PATH": str(empty_bin), "PROBES": str(Path(cwd) / "probes")},
                capture_output=True, text=True,
            )
            probes = (Path(cwd) / "probes").read_text().splitlines()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("venv-python", result.stdout)
        self.assertIn("--version", result.stdout)
        # Each candidate starts once to tell its version; only the chosen one runs sb.
        self.assertEqual([line.split()[:2] for line in probes[:2]], [["old-python", "-S"], ["venv-python", "-S"]])
        self.assertEqual(len(probes), 3)

    def test_the_real_probe_accepts_this_python(self):
        """The probe text itself, taken from the file, on a supported interpreter."""
        line = next(line for line in (REPO / "sb").read_text().splitlines() if "sys.version_info<" in line)
        code = line.split("-c '", 1)[1].split("'", 1)[0]
        for version, expected in (("", 0), ("import sys;sys.version_info=(3,11);", 1)):
            result = run_test_process([sys.executable, "-S", "-c", version + code], capture_output=True, text=True)
            self.assertEqual(result.returncode, expected, result.stderr)


class ReadyVenvTests(unittest.TestCase):
    """A Python without PyYAML starts again in a complete .cli-venv before importing the CLI."""

    def run_entry(self, *, stamp=None, venv=True):
        with tempfile.TemporaryDirectory() as folder:
            repo = Path(folder).resolve() / "repo"
            (repo / "sandbox" / "controller_update").mkdir(parents=True)
            shutil.copyfile(REPO / "sb", repo / "sb")
            shutil.copyfile(REPO / "sandbox" / "cli_errors.py", repo / "sandbox" / "cli_errors.py")
            (repo / "requirements-cli.txt").write_text("PyYAML\n")
            for package in ("sandbox", "sandbox/controller_update"):
                (repo / package / "__init__.py").write_text("")
            (repo / "sandbox" / "controller_update" / "usage.py").write_text(
                "import contextlib\ndef open_lock(_root):\n    return contextlib.nullcontext()\n")
            shutil.copyfile(REPO / "sandbox" / "ready_venv.py", repo / "sandbox" / "ready_venv.py")
            (repo / "sandbox" / "cli.py").write_text("def main(**_):\n    print('cli imported here')\n")
            if venv:
                python = repo / ".cli-venv" / "bin" / "python"
                python.parent.mkdir(parents=True)
                _fake_python(python, "venv-python", 0)
                ready = hashlib.sha256(b"PyYAML\n").hexdigest()
                (repo / ".cli-venv" / ".requirements-cli.sha256").write_text((stamp or ready) + "\n")
            # -S hides site-packages, so PyYAML is not importable.
            result = run_test_process([sys.executable, "-S", str(repo / "sb"), "job-status", "a b"], cwd=folder,
                                      env={"PATH": "/usr/bin:/bin", "PROBES": str(Path(folder) / "probes")},
                                      capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout.strip(), str(repo / "sb")

    def test_a_ready_venv_is_entered_at_once_with_the_same_arguments(self):
        output, entry = self.run_entry()
        self.assertEqual(output, f"venv-python {entry} job-status a b")

    def test_an_outdated_or_missing_venv_is_left_to_the_ordinary_bootstrap(self):
        self.assertEqual(self.run_entry(stamp="0" * 64)[0], "cli imported here")
        self.assertEqual(self.run_entry(venv=False)[0], "cli imported here")


if __name__ == "__main__":
    unittest.main()
