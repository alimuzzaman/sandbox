"""Task 1.6 CLI paper cuts: repeated secrets-run flags, remote ssh length,
and quiet controller auto-update skips with a structured outcome."""
import argparse
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sandbox.commands import secrets as secrets_cmd  # noqa: E402
from sandbox.controller_update import hook  # noqa: E402
from sandbox.controller_update.models import (  # noqa: E402
    NoAction, Skip, SkipReason,
)
from sandbox.secrets import SecretBrokerError  # noqa: E402
from tests.subprocess_support import run_test_process  # noqa: E402

ENTRY = Path("/opt/example/sandbox/sb")
NOT_ON_UPSTREAM = ("sb: controller not updated: remote demo runs 2222222, "
                   "which is not on origin/main.")


class SbCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        (self.home / "sandbox").mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def sb(self, *argv):
        return run_test_process(
            [sys.executable, str(ROOT / "sb"), *argv],
            env={"SANDBOX_HOME": str(self.home / "sandbox"), "HOME": str(self.home),
                 "SANDBOX_AUTO_UPDATE": "0"},
            cwd=str(self.home), capture_output=True, text=True,
        )


class SecretsRunRepeatedFlags(SbCase):
    ARGS = ("secrets", "run", "--source", "personal", "--key", "A", "--destination", "B",
            "--key", "C", "--destination", "D", "--", "true")

    def test_repeated_pairs_are_refused_naming_both_flags(self):
        result = self.sb(*self.ARGS)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("selection_invalid", result.stderr)
        self.assertIn("--key given 2 times", result.stderr)
        self.assertIn("--destination given 2 times", result.stderr)
        self.assertIn("--secret KEY=DEST", result.stderr)
        self.assertEqual(result.stdout, "")

    def test_json_refusal_is_structured(self):
        result = self.sb("secrets", "run", "--json", "--source", "personal",
                         "--key", "A", "--key", "C", "--", "true")
        self.assertEqual(result.returncode, 1, result.stderr)
        payload = json.loads(result.stdout)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["operation"], "run")
        self.assertEqual(payload["error"]["code"], "selection_invalid")
        self.assertIn("--key given 2 times", payload["error"]["message"])
        self.assertIn("--secret KEY=DEST", payload["error"]["remedy"])

    def test_single_flags_and_repeated_secret_pass_the_check(self):
        parser = argparse.ArgumentParser()
        secrets_cmd.configure_parser(parser)
        for argv in (["run", "--source", "s", "--key", "A", "--destination", "B", "true"],
                     ["run", "--source", "s", "--secret", "A=B", "--secret", "C=D", "true"]):
            args = parser.parse_args(argv)
            secrets_cmd._refuse_repeated_flags(args)  # does not raise
        args = parser.parse_args(["run", "--source", "s", "--key", "A", "--key", "C", "true"])
        self.assertEqual(args.key, "C")
        with self.assertRaises(SecretBrokerError):
            secrets_cmd._refuse_repeated_flags(args)


class RemoteSshCommandLength(SbCase):
    def test_refusal_states_limit_and_length(self):
        command = "x" * 4100
        result = self.sb("remote", "ssh", "demo", "--command", command,
                         "--confirm", "--reason", "test")
        self.assertEqual(result.returncode, 1)
        self.assertIn("ssh_command_too_long", result.stderr)
        self.assertIn("4100 characters (4100 bytes)", result.stderr)
        self.assertIn("limit is 4096 characters", result.stderr)
        self.assertIn("script", result.stderr)

    def test_json_refusal_carries_numbers(self):
        command = "é" * 4097
        result = self.sb("remote", "ssh", "demo", "--command", command,
                         "--confirm", "--reason", "test", "--json")
        self.assertEqual(result.returncode, 1, result.stderr)
        error = json.loads(result.stdout)["error"]
        self.assertEqual(error["code"], "ssh_command_too_long")
        self.assertEqual((error["limit_chars"], error["length_chars"], error["length_bytes"]),
                         (4096, 4097, 8194))

    def test_command_at_the_limit_is_not_refused_for_length(self):
        result = self.sb("remote", "ssh", "demo", "--command", "x" * 4096,
                         "--confirm", "--reason", "test")
        self.assertNotIn("too long", result.stderr)
        self.assertIn("no remote named 'demo'", result.stderr)


class AutoUpdateOutcome(unittest.TestCase):
    def call(self, args, decision, environ=None):
        stderr = io.StringIO()
        hook.maybe_auto_update(
            args, [str(ENTRY), "remote", "status", "demo"], environ=environ or {},
            root=ENTRY.parent, entry=ENTRY, execve=lambda *a: None, python="python",
            engine_run=lambda root, *, is_enabled: decision, config_enabled=lambda: True,
            stderr=stderr, stdout=io.StringIO(), main_file=str(ENTRY),
        )
        return stderr.getvalue(), hook.last_outcome()

    def test_not_on_upstream_is_quiet_but_recorded(self):
        err, outcome = self.call(argparse.Namespace(cmd="remote"),
                                 Skip(SkipReason.NOT_ON_UPSTREAM, NOT_ON_UPSTREAM))
        self.assertEqual(err, "")
        self.assertEqual(outcome["status"], "skipped")
        self.assertEqual(outcome["reason"], "not_on_upstream")
        self.assertTrue(outcome["quiet"])
        self.assertEqual(outcome["notice"], NOT_ON_UPSTREAM)

    def test_not_on_upstream_prints_when_auto_update_is_asked_for(self):
        err, _ = self.call(argparse.Namespace(cmd="remote"),
                           Skip(SkipReason.NOT_ON_UPSTREAM, NOT_ON_UPSTREAM),
                           environ={"SANDBOX_AUTO_UPDATE": "1"})
        self.assertEqual(err, NOT_ON_UPSTREAM + "\n")

    def test_other_skips_still_print(self):
        err, outcome = self.call(argparse.Namespace(cmd="remote"),
                                 Skip(SkipReason.DIRTY, "sb: controller not updated: dirty."))
        self.assertEqual(err, "sb: controller not updated: dirty.\n")
        self.assertFalse(outcome["quiet"])

    def test_machine_output_records_not_checked_without_running(self):
        err, outcome = self.call(argparse.Namespace(cmd="remote", json=True),
                                 Skip(SkipReason.DIRTY, "never"))
        self.assertEqual(err, "")
        self.assertEqual(outcome, {"status": "not_checked", "reason": "machine_output"})

    def test_no_action_is_recorded(self):
        _, outcome = self.call(argparse.Namespace(cmd="remote"), NoAction(SkipReason.NO_HINT))
        self.assertEqual(outcome, {"status": "no_action", "reason": "no_hint"})


if __name__ == "__main__":
    unittest.main()
