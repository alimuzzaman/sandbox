import subprocess
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from sandbox.commands.debug import cmd_selftest


class TestSelftestEnvironment(unittest.TestCase):
    @patch("sandbox.commands.debug.ok")
    @patch("subprocess.run", return_value=SimpleNamespace(returncode=0))
    def test_selftest_child_excludes_unrelated_parent_keys(self, run, _ok):
        parent = {"PATH": "/synthetic/bin", "UNRELATED_SYNTHETIC": "absent"}
        with patch("sandbox.services.environment.os.environ", parent):
            cmd_selftest({}, SimpleNamespace())

        child_environment = run.call_args.kwargs["env"]
        self.assertEqual(child_environment["PATH"], "/synthetic/bin")
        self.assertEqual(child_environment["PYTHONUTF8"], "1")
        self.assertEqual(child_environment["PYTHONPATH"], str(Path(__file__).resolve().parents[1]))
        self.assertIn("sandbox-selftest-", child_environment["SANDBOX_HOME"])
        self.assertFalse(Path(child_environment["SANDBOX_HOME"]).exists())
        self.assertNotIn("UNRELATED_SYNTHETIC", child_environment)
        self.assertEqual(run.call_args.kwargs["timeout"], 2100)
        self.assertIs(run.call_args.kwargs["shell"], False)

    @patch("sandbox.commands.debug.die")
    @patch("subprocess.run", side_effect=subprocess.TimeoutExpired(["unittest"], 2100))
    def test_suite_timeout_is_a_bounded_failure(self, _run, die):
        cmd_selftest({}, SimpleNamespace())
        die.assert_called_once_with("selftest: the Python suite exceeded 35 minutes and did not finish")
