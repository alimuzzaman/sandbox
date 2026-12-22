"""Leaf ``--help`` for the flat mega-parsers (turn-efficiency Task 1.1)."""

from __future__ import annotations

import argparse
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from sandbox import cli, cli_help
from tests.subprocess_support import run_test_process

ROOT = Path(__file__).resolve().parents[1]

BUDGETED = (
    "host stack down", "host stack up", "host stack list", "host destroy", "host exec",
    "host apply", "host login-url", "remote list", "remote ssh", "resources status",
    "resources routine", "workspace list", "workspace release", "instance delete",
    "instance list", "feedback list", "host logs", "job-start", "ci run",
)


class _Captured(Exception):
    pass


def _real_parser() -> argparse.ArgumentParser:
    """Build the real top-level parser by stopping main() at parse time."""
    captured = {}
    original = argparse.ArgumentParser.parse_args

    def capture(self, *args, **kwargs):
        if self.prog == "sandbox":
            captured["parser"] = self
            raise _Captured
        return original(self, *args, **kwargs)

    with mock.patch.object(argparse.ArgumentParser, "parse_args", capture), \
            mock.patch.object(sys, "argv", ["sb", "version"]), \
            mock.patch.object(cli_help, "leaf_help", return_value=None):
        try:
            cli.main()
        except _Captured:
            pass
    return captured["parser"]


def _subparser(parser, name):
    sub = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    return sub.choices[name]


class LeafHelpTableParityTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.parser = _real_parser()

    def test_every_listed_flag_exists_on_its_real_parser(self):
        for command, table in cli_help.LEAVES.items():
            options = _subparser(self.parser, command)._option_string_actions
            positionals = [a for a in _subparser(self.parser, command)._actions
                           if not a.option_strings]
            action_choices = set(positionals[0].choices or ())
            for path, leaf in table.items():
                with self.subTest(command=command, path=path):
                    if path:
                        self.assertIn(path[0], action_choices)
                    for flag in leaf.flags:
                        self.assertIn(flag, options)
                        self.assertNotEqual(options[flag].help, argparse.SUPPRESS)
                    self.assertTrue(leaf.example.startswith(f"sb {command} {' '.join(path)}"))

    def test_host_table_honours_cmd_host_refusals(self):
        # Flags sandbox/commands/hosting.py:cmd_host refuses outside one action.
        exclusive = {
            "--repo": {"follow"}, "--stack-template": {"follow"}, "--prepare": {"follow"},
            "--prepare-timeout": {"follow"}, "--stack": {"share"}, "--path": {"share"},
            "--entry": {"share"}, "--initializer": {"diagnose"}, "--local-images": {"apply"},
            "--all": {"validate", "status"}, "--upstream": {"tailnet-name"},
        }
        for path, leaf in cli_help.LEAVES["host"].items():
            for flag in leaf.flags:
                if flag in exclusive:
                    with self.subTest(path=path, flag=flag):
                        self.assertIn(path[0], exclusive[flag])

    def test_leaf_help_lists_only_its_flags(self):
        text = cli_help.leaf_help(self.parser, ["host", "stack", "down", "--help"])
        self.assertIn("--name", text)
        self.assertIn("--confirm", text)
        for unrelated in ("--settlement-predecessor", "--template", "--verified-plan",
                          "--upstream", "--local-images"):
            self.assertNotIn(unrelated, text)

    def test_passthrough_help_is_not_intercepted(self):
        argv = ["host", "exec", "--name", "x", "--", "wp", "--help"]
        self.assertIsNone(cli_help.leaf_help(self.parser, argv))
        self.assertEqual(cli_help.expand_help_all(["host", "--", "x", "--help-all"]),
                         ["host", "--", "x", "--help-all"])

    def test_flag_before_action_forms_resolve_the_same_leaf(self):
        expected = cli_help.leaf_help(self.parser, ["host", "stack", "down", "--help"])
        for argv in (["host", "--remote", "x", "stack", "down", "--help"],
                     ["host", "stack", "--remote=x", "down", "-h"],
                     ["--instance", "host", "host", "stack", "down", "--help"]):
            with self.subTest(argv=argv):
                self.assertEqual(cli_help.leaf_help(self.parser, argv), expected)

    def test_unknown_action_and_help_all_fall_through(self):
        self.assertIsNone(cli_help.leaf_help(self.parser, ["host", "--help"]))
        self.assertIsNone(cli_help.leaf_help(self.parser, ["host", "stack", "down", "--help-all"]))
        self.assertIsNone(cli_help.leaf_help(self.parser, ["--help", "host", "stack", "down"]))
        self.assertIsNone(cli_help.leaf_help(self.parser, ["host", "stack", "down"]))

    def test_flag_order_parse_parity_is_unchanged(self):
        forms = (
            ["host", "--remote", "R", "stack", "list"],
            ["host", "stack", "--remote=R", "list"],
            ["host", "stack", "list", "--remote", "R"],
        )
        parsed = [vars(self.parser.parse_args(form)) for form in forms]
        for namespace in parsed:
            self.assertEqual(namespace["cmd"], "host")
            self.assertEqual(namespace["action"], "stack")
            self.assertEqual(namespace["image_action"], "list")
            self.assertEqual(namespace["remote"], "R")
        self.assertEqual(parsed[0], parsed[1])
        self.assertEqual(parsed[1], parsed[2])


class LeafHelpProcessTest(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.env = {"SANDBOX_HOME": home.name, "SANDBOX_AUTO_UPDATE": "0", "COLUMNS": "100"}

    def _sb(self, *argv):
        return run_test_process([sys.executable, str(ROOT / "sb"), *argv], env=self.env,
                                cwd=str(ROOT), capture_output=True, text=True)

    def test_leaf_help_fits_the_line_budget(self):
        for leaf in BUDGETED:
            with self.subTest(leaf=leaf):
                result = self._sb(*leaf.split(), "--help")
                self.assertEqual(result.returncode, 0, result.stderr)
                lines = result.stdout.splitlines()
                self.assertLessEqual(len(lines), 30, result.stdout)
                self.assertTrue(lines[0].startswith(f"usage: sb {leaf}"), lines[0])
                self.assertIn("example:", lines)
                self.assertEqual(lines[-1], f"Pass --help-all to see all {leaf.split()[0]} options.")

    def test_flag_before_action_renders_leaf_help(self):
        result = self._sb("host", "--remote", "x", "stack", "down", "--help")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(result.stdout.startswith("usage: sb host stack down"))

    def test_help_all_prints_full_flat_help(self):
        result = self._sb("host", "stack", "down", "--help-all")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertGreater(len(result.stdout.splitlines()), 100)
        self.assertIn("--settlement-predecessor", result.stdout)


if __name__ == "__main__":
    unittest.main()
