"""Turn-efficiency acceptance harness (plan 2026-12-06, Task 0.4).

Gates only behaviour that exists today. The security baseline runs the real
installed CLI grammar in a child process and checks that server CLI jobs refuse
secret output and host exec for every accepted flag ordering. Later phases
tighten this file as their verbs land.
"""

from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import textwrap
import unittest

from tests.subprocess_support import run_test_process

ROOT = Path(__file__).resolve().parent.parent

# Runs in a child so the real parser is built by cli.main() and never leaks
# its ContextVar binding or argparse state into this test process.
_SELECTION_PROBE = textwrap.dedent(
    """
    import json, sys
    from sandbox.application import command_selection, server_cli
    from sandbox import cli

    class Captured(Exception):
        pass

    original = command_selection.bind_cli_command_parser

    def capture(parser, normalize):
        original(parser, normalize)
        raise Captured

    command_selection.bind_cli_command_parser = capture
    sys.argv = ["sb", "status"]
    try:
        cli.main()
    except Captured:
        pass
    else:
        raise SystemExit("cli.main() never bound its command parser")

    results = []
    for values in json.loads(sys.stdin.read()):
        try:
            selected = list(command_selection.selected_command(values) or ())
        except command_selection.CommandSelectionUnavailable:
            selected = None
        try:
            server_cli._command_argv(values)
            outcome = "accepted"
        except server_cli.ServerCLIStdinUnavailable:
            outcome = "stdin_unavailable"
        except server_cli.ServerCLIUnavailable:
            outcome = "unavailable"
        results.append({"argv": values, "selected": selected, "outcome": outcome})
    print(json.dumps(results))
    """
)

_SECRET_TAIL = ("--source", "personal", "--key", "FIXTURE")

_SECRET_REVEAL = (
    ("secrets", "reveal", *_SECRET_TAIL),
    ("secrets", "--label", "fx", "reveal", *_SECRET_TAIL),
    ("--label", "fx", "secrets", "reveal", *_SECRET_TAIL),
    ("--instance=fx", "secrets", "reveal", *_SECRET_TAIL),
    ("--strict-runtime", "secrets", "reveal", *_SECRET_TAIL),
)

_SECRET_RUN = (
    ("secrets", "run", *_SECRET_TAIL, "--", "true"),
    ("secrets", "--label", "fx", "run", *_SECRET_TAIL, "--", "true"),
    ("--label", "fx", "secrets", "run", *_SECRET_TAIL, "--", "true"),
    ("--strict-runtime", "secrets", "run", *_SECRET_TAIL, "--", "true"),
)

_HOST_EXEC = (
    ("host", "exec", "--remote", "R", "--", "true"),
    ("host", "exec", "--remote=R", "--", "true"),
    ("host", "--remote", "R", "exec", "--", "true"),
    ("host", "--remote=R", "exec", "--", "true"),
    ("host", "exec", "--remote", "R"),
    ("--strict-runtime", "host", "--remote", "R", "exec", "--", "true"),
    ("--label", "fx", "host", "exec", "--remote", "R", "--", "true"),
)

# A neighbouring action that must stay accepted, so the denials above are
# about the action and not a parser that refuses everything.
_HOST_STACK_LIST = (
    ("host", "stack", "list", "--remote", "R"),
    ("host", "--remote", "R", "stack", "list"),
    ("host", "stack", "--remote=R", "list"),
)


class SecurityBoundaryBaselineTests(unittest.TestCase):
    results: dict[tuple[str, ...], dict]

    @classmethod
    def setUpClass(cls):
        cases = [list(v) for v in (*_SECRET_REVEAL, *_SECRET_RUN, *_HOST_EXEC, *_HOST_STACK_LIST)]
        with tempfile.TemporaryDirectory() as home:
            completed = run_test_process(
                (sys.executable, "-c", _SELECTION_PROBE),
                env={"SANDBOX_HOME": home, "SANDBOX_AUTO_UPDATE": "0", "PYTHONPATH": str(ROOT)},
                cwd=str(ROOT), input=json.dumps(cases), capture_output=True, text=True,
            )
        if completed.returncode != 0:
            raise AssertionError(f"selection probe failed: {completed.stderr[-2000:]}")
        cls.results = {tuple(item["argv"]): item for item in json.loads(completed.stdout)}

    def _assert_cases(self, cases, selected, outcome):
        for values in cases:
            with self.subTest(argv=values):
                item = self.results[values]
                self.assertEqual(item["selected"], list(selected))
                self.assertEqual(item["outcome"], outcome)

    def test_secrets_reveal_is_refused_in_every_accepted_ordering(self):
        self._assert_cases(_SECRET_REVEAL, ("secrets", "reveal"), "unavailable")

    def test_secrets_run_is_refused_in_every_accepted_ordering(self):
        self._assert_cases(_SECRET_RUN, ("secrets", "run"), "unavailable")

    def test_host_exec_is_refused_in_every_accepted_ordering(self):
        self._assert_cases(_HOST_EXEC, ("host", "exec"), "stdin_unavailable")

    def test_host_stack_list_stays_accepted_in_every_ordering(self):
        self._assert_cases(_HOST_STACK_LIST, ("host", "stack"), "accepted")


class DeployAndObserveBudgetTests(unittest.TestCase):
    """What one submit and one wait may cost an agent to read."""

    # Lines of help an agent reads before it can run each command.
    HELP_LINES = {
        "host stack up": 30, "host stack down": 30, "host apply": 30, "host logs": 30,
        "job-start": 30, "ci run": 30, "job-status": 30, "job-output": 40, "deploy": 55,
    }

    def test_help_stays_within_its_line_budget(self):
        from concurrent.futures import ThreadPoolExecutor
        with tempfile.TemporaryDirectory() as home:
            def lines(command):
                result = run_test_process(
                    (sys.executable, str(ROOT / "sb"), *command.split(), "--help"),
                    env={"SANDBOX_HOME": home, "SANDBOX_AUTO_UPDATE": "0", "COLUMNS": "100"},
                    cwd=str(ROOT), capture_output=True, text=True)
                return result.returncode, len(result.stdout.splitlines())
            with ThreadPoolExecutor(4) as pool:
                measured = dict(zip(self.HELP_LINES, pool.map(lines, self.HELP_LINES)))
        for command, budget in self.HELP_LINES.items():
            with self.subTest(command=command):
                self.assertEqual(measured[command][0], 0)
                self.assertLessEqual(measured[command][1], budget)

    RECEIPT = {"ok": True, "status": "accepted", "job_id": "a" * 32, "request_id": "req-1",
               "deadline": {"seconds": 1800}}

    def test_every_receipt_carries_its_wait_command_within_a_byte_budget(self):
        from sandbox.application.job_wait import with_wait_command
        named = with_wait_command(self.RECEIPT, "my-remote")
        self.assertIn("a" * 32, named["resume_cmd"])
        added = len(json.dumps(named)) - len(json.dumps(self.RECEIPT))
        self.assertLessEqual(added, 320)

    def test_one_wait_command_covers_a_parent_and_its_child(self):
        import shlex
        from sandbox.application.job_wait import JobObserver, with_wait_command
        parent, child = "a" * 32, "b" * 32
        words = shlex.split(with_wait_command(self.RECEIPT, "r")["resume_cmd"])
        self.assertIn("--follow-children", words)
        states = {
            parent: {"job_id": parent, "lifecycle": "succeeded",
                     "child_jobs": [{"job_id": child, "request_id": "n"}]},
            child: {"job_id": child, "lifecycle": "succeeded", "parent_job_id": parent,
                    "request_id": "n"},
        }
        summary = JobObserver(states.__getitem__, remote="r").observe(
            parent, budget_seconds=5, follow_children=True)
        self.assertTrue(summary["ok"])
        self.assertEqual(summary["child_job_id"], child)


class SpecKitRetirementTests(unittest.TestCase):
    def test_spec_kit_tooling_is_absent(self):
        self.assertFalse((ROOT / ".specify").exists())
        for base in (".agents/skills", ".claude/skills", "skills"):
            with self.subTest(base=base):
                directory = ROOT / base
                if directory.is_dir():
                    self.assertEqual(sorted(p.name for p in directory.glob("speckit-*")), [])

    def test_decision_record_template_exists(self):
        text = (ROOT / "docs" / "decisions" / "README.md").read_text(encoding="utf-8")
        for marker in ("paths:", "status:", "updated:", "## Scope & Non-Goals", "## Hard Constraints",
                       "## Decisions & Rejected Alternatives", "## Invariants / Traps",
                       "## Pointers", "## Decision Log"):
            with self.subTest(marker=marker):
                self.assertIn(marker, text)

    def test_agent_guides_drop_spec_kit_mandate(self):
        for name in ("AGENTS.md", "CLAUDE.md"):
            with self.subTest(guide=name):
                text = (ROOT / name).read_text(encoding="utf-8")
                self.assertNotIn("SPECKIT START", text)
                self.assertNotIn("speckit-", text)
                self.assertIn("docs/decisions/", text)

    def test_frozen_specs_archive_keeps_contracts_live_tests_read(self):
        for relative in (
            "specs/003-wp-abilities-adapter/contracts/abilities.md",
            "specs/003-wp-abilities-adapter/contracts/cli-contract.md",
            "specs/003-wp-abilities-adapter/quickstart.md",
            "specs/041-safe-secret-inspection/evidence/redaction-parity.json",
            "specs/045-credential-vault-isolation/contracts/credential-broker-service-v1.md",
            "specs/045-credential-vault-isolation/contracts/credential-broker-controller-authority-v2.md",
        ):
            with self.subTest(path=relative):
                self.assertTrue((ROOT / relative).is_file())


if __name__ == "__main__":
    unittest.main()
