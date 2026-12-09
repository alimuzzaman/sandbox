"""`host` positionals are moved ahead of its options before argparse runs.

Python before 3.12.7 refuses ``host stack --remote R list`` (the optional
positionals are matched as empty once an option follows the action), so the
CLI reorders the ``host`` segment itself. The real-CLI orderings are covered by
``tests/test_turn_efficiency_budgets.py`` on the remote's Python 3.12.3.
"""
import argparse
import unittest

from sandbox.application.command_selection import host_positionals_first


def _parser():
    parser = argparse.ArgumentParser()
    parser.add_argument("--strict", action="store_true")
    sub = parser.add_subparsers(dest="cmd")
    host = sub.add_parser("host")
    host.add_argument("action")
    host.add_argument("image_action", nargs="?")
    host.add_argument("fqdn", nargs="?")
    host.add_argument("--remote")
    host.add_argument("--confirm", action="store_true")
    host.add_argument("--tag", action="append")
    host.add_argument("--timeout", type=int)
    other = sub.add_parser("wp")
    other.add_argument("rest", nargs="*")
    return parser


class HostPositionalsFirst(unittest.TestCase):
    def setUp(self):
        self.parser = _parser()

    def reorder(self, *argv):
        return host_positionals_first(self.parser, list(argv))

    def test_moves_positionals_ahead_of_options_in_the_host_segment(self):
        self.assertEqual(self.reorder("host", "stack", "--remote", "R", "list"),
                         ["host", "stack", "list", "--remote", "R"])
        self.assertEqual(self.reorder("host", "stack", "--remote=R", "list"),
                         ["host", "stack", "list", "--remote=R"])
        self.assertEqual(self.reorder("--strict", "host", "stack", "--confirm", "list", "x.example"),
                         ["--strict", "host", "stack", "list", "x.example", "--confirm"])

    def test_options_keep_their_order_and_values(self):
        self.assertEqual(self.reorder("host", "share", "--tag", "a", "create", "--tag", "b"),
                         ["host", "share", "create", "--tag", "a", "--tag", "b"])

    def test_every_ordering_parses_to_the_same_namespace(self):
        expected = vars(self.parser.parse_args(["host", "stack", "list", "--remote", "R"]))
        for argv in (("host", "stack", "--remote", "R", "list"),
                     ("host", "--remote", "R", "stack", "list"),
                     ("host", "stack", "--remote=R", "list"),
                     ("host", "stack", "--rem", "R", "list")):
            with self.subTest(argv=argv):
                self.assertEqual(vars(self.parser.parse_args(self.reorder(*argv))), expected)

    def test_nothing_after_the_separator_moves(self):
        self.assertEqual(self.reorder("host", "exec", "--remote", "R", "--", "ls", "--all", "x"),
                         ["host", "exec", "--remote", "R", "--", "ls", "--all", "x"])

    def test_unknown_or_incomplete_tokens_leave_argv_as_written(self):
        for argv in (("host", "stack", "--bogus", "list"),
                     ("host", "stack", "-xyz", "list"),
                     ("host", "stack", "list", "--remote"),
                     ("--unknown", "host", "stack", "--remote", "R", "list")):
            with self.subTest(argv=argv):
                self.assertEqual(self.reorder(*argv), list(argv))

    def test_other_commands_are_untouched(self):
        self.assertEqual(self.reorder("wp", "--remote", "R", "plugin", "list"),
                         ["wp", "--remote", "R", "plugin", "list"])
        self.assertEqual(self.reorder("status"), ["status"])


if __name__ == "__main__":
    unittest.main()
