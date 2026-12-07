"""Leaf ``--help`` keeps whole flag contracts; ``resources --budget`` is checked locally."""

from __future__ import annotations

import argparse
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

from sandbox import cli_help
from tests.subprocess_support import run_test_process

ROOT = Path(__file__).resolve().parent.parent


class LeafHelpContractTest(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.env = {"SANDBOX_HOME": home.name, "SANDBOX_AUTO_UPDATE": "0", "COLUMNS": "100"}

    def test_remote_ssh_help_shows_the_whole_confirm_requirement(self):
        result = run_test_process([sys.executable, str(ROOT / "sb"), "remote", "ssh", "--help"],
                                  env=self.env, cwd=str(ROOT), capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("read-onl...", result.stdout)
        joined = " ".join(result.stdout.split())
        self.assertIn("required for every direct `remote ssh` command "
                      "(including read-only commands)", joined)
        self.assertIn("that command also requires `--confirm`", joined)
        self.assertTrue(all(len(line) <= 100 for line in result.stdout.splitlines()),
                        result.stdout)

    def test_overflow_is_cut_at_a_clause_not_mid_word(self):
        text = ("required for every direct `remote ssh` command (including read-only "
                "commands); also allow protected remote service or Docker-pool mutations")
        lines = cli_help._fit("  " + "--confirm".ljust(28) + " ", text, 100, 2)
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[1].endswith("commands); ..."), lines)

    def test_clause_keeps_unscoped_continuations_of_its_scope(self):
        text = ("required with `remote ssh`: exact operator command to run directly "
                "over SSH; that command also requires `--confirm`")
        self.assertEqual(
            cli_help._clause(text, ("ssh",)),
            "exact operator command to run directly over SSH; "
            "that command also requires `--confirm`",
        )

    def test_leaf_folds_wrapped_flags_to_stay_within_its_line_budget(self):
        parser = argparse.ArgumentParser(prog="sb demo")
        flags = []
        for index in range(30):
            flag = f"--flag{index}"
            parser.add_argument(flag, action="store_true",
                                help="a long description that needs a second line " * 2)
            flags.append(flag)
        size = mock.patch.object(cli_help.shutil, "get_terminal_size",
                                 return_value=os.terminal_size((100, 24)))
        with size:
            # 4 header + 5 trailer lines leave 21 lines: 3 flags keep two lines each.
            short = cli_help.Leaf("Demo.", tuple(flags[:3]), "sb demo run")
            lines = cli_help.render("demo", parser, ("run",), short).splitlines()
            self.assertEqual(len(lines), 4 + 3 * 2 + 5)
            # 15 flags need 30 lines wrapped; 9 of them fold back to one line.
            leaf = cli_help.Leaf("Demo.", tuple(flags[:15]), "sb demo run")
            lines = cli_help.render("demo", parser, ("run",), leaf).splitlines()
            self.assertEqual(len(lines), cli_help._LEAF_LINES)
            self.assertTrue(all(len(line) <= 100 for line in lines))


class ResourcesBudgetTest(unittest.TestCase):
    def _parser(self):
        from sandbox.commands.resources import configure_parser
        parser = argparse.ArgumentParser()
        configure_parser(parser)
        return parser

    def _run(self, argv):
        """Run cmd_resources with every service entry point failing loudly."""
        from sandbox.commands import resources
        from sandbox.resources import detached
        calls = []

        def forbidden(name):
            def call(*_args, **_kwargs):
                calls.append(name)
                raise AssertionError(f"{name} reached")
            return call

        args = self._parser().parse_args(argv)
        output = io.StringIO()
        code = 0
        with mock.patch.object(resources, "resource_service", forbidden("resource_service")), \
                mock.patch.object(resources, "reclaim_service", forbidden("reclaim_service")), \
                mock.patch.object(resources, "node_store_service", forbidden("node_store_service")), \
                mock.patch.object(resources, "host_memory_status", forbidden("host_memory_status")), \
                mock.patch.object(resources, "host_memory_plan", forbidden("host_memory_plan")), \
                mock.patch.object(detached, "start", forbidden("detached.start")), \
                redirect_stdout(output):
            try:
                resources.cmd_resources({}, args)
            except SystemExit as exc:
                code = exc.code
        return code, output.getvalue(), calls

    def test_out_of_range_budget_is_refused_before_any_remote_call(self):
        for value in ("3601", "5000", "0", "-5", "nan", "inf", "-inf"):
            for extra in ((), ("--remote", "remote-a")):
                with self.subTest(budget=value, extra=extra):
                    code, out, calls = self._run(
                        ["status", *extra, f"--budget={value}", "--json"])
                    self.assertEqual(code, 1)
                    self.assertEqual(calls, [])
                    payload = json.loads(out)
                    self.assertFalse(payload["ok"])
                    self.assertEqual(payload["status"], "refused")
                    self.assertEqual(payload["error"]["code"], "invalid_budget")
                    self.assertIn("at most 3600 seconds", payload["error"]["message"])

    def test_text_mode_names_the_limit(self):
        code, out, calls = self._run(["status", "--remote", "remote-a", "--budget", "3601"])
        self.assertEqual((code, calls), (1, []))
        self.assertIn("invalid_budget: --budget must be more than 0 and at most 3600 seconds",
                      out)

    def test_every_budget_consumer_is_checked(self):
        cases = (
            (["plan", "--scope", "cache"], 3600),
            (["plan", "--tier", "safe"], 3600),
            (["cleanup", "--scope", "cache", "--confirm"], 3600),
            (["plan", "--node-store-family", "fam"], 3600),
            (["status", "--detach"], 3600),
            (["monitor"], 3600),
            (["swap-status"], 300),
            (["swap-plan", "--size-gib", "2"], 300),
            (["swap-history"], 300),
        )
        for argv, limit in cases:
            with self.subTest(argv=argv):
                code, out, calls = self._run(
                    [*argv, "--remote", "remote-a", "--budget", str(limit + 1), "--json"])
                self.assertEqual((code, calls), (1, []))
                payload = json.loads(out)
                self.assertFalse(payload["ok"])
                self.assertEqual(payload["error"]["code"], "invalid_budget")
                self.assertIn(f"at most {limit} seconds", payload["error"]["message"])

    def test_in_range_budgets_pass_validation(self):
        from sandbox.commands import resources
        for value in ("1800", "3600", "0.5"):
            with self.subTest(budget=value):
                args = self._parser().parse_args(["status", "--budget", value])
                self.assertIsNone(resources._invalid_budget(args))
        args = self._parser().parse_args(["swap-status", "--budget", "300"])
        self.assertIsNone(resources._invalid_budget(args))
        args = self._parser().parse_args(["status"])
        self.assertIsNone(resources._invalid_budget(args))

    def test_valid_budget_reaches_the_service(self):
        for value in ("1800", "3600"):
            with self.subTest(budget=value), \
                    self.assertRaisesRegex(AssertionError, "resource_service reached"):
                self._run(["status", "--remote", "remote-a", "--budget", value, "--json"])


if __name__ == "__main__":
    unittest.main()
