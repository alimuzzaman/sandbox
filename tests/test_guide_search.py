"""`sb guide --search` and the intent-grouped guide (plan 2026-12-06, Task 1.2)."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from tests.subprocess_support import run_test_process

ROOT = Path(__file__).resolve().parents[1]
INTENTS = ["discover", "run-tests", "local-dev", "remote-jobs", "hosted-stacks", "exec-debug", "teardown"]


def _guide(*argv: str, cwd: str) -> "object":
    return run_test_process(
        [str(ROOT / "sb"), "guide", *argv],
        env={"SANDBOX_PROJECT_ROOTS": str(ROOT)},
        cwd=cwd, capture_output=True, text=True, check=False,
    )


class GuideSearchTests(unittest.TestCase):
    """Run from an empty directory: no sandbox config, no live stack."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.cwd = self._tmp.name

    def _search(self, keyword: str) -> dict:
        result = _guide("--search", keyword, "--json", cwd=self.cwd)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def _commands(self, keyword: str) -> list[str]:
        return [item["command"] for item in self._search(keyword)["matches"]]

    def test_stack_returns_list_up_down_and_exec_recipes(self):
        commands = self._commands("stack")
        for fragment in ("host stack list --remote <R> --json",
                         "host stack up --remote <R>",
                         "host stack down --remote <R> --name <slug> --confirm",
                         "host exec -n --remote <R> --name <slug> --service <svc> -- <cmd>"):
            self.assertTrue(any(fragment in command for command in commands), (fragment, commands))
        self.assertFalse(any(command.endswith(" down") for command in commands), commands)

    def test_delete_synonyms_return_the_same_teardown_recipes(self):
        expected = self._commands("delete")
        self.assertTrue(any("instance delete <name>" in command for command in expected))
        self.assertTrue(any("workspace release <name> --remote <R>" in command for command in expected))
        for synonym in ("rm", "destroy", "teardown"):
            with self.subTest(synonym=synonym):
                self.assertEqual(self._commands(synonym), expected)

    def test_exec_matches_exec_recipes_not_the_whole_debug_group(self):
        commands = self._commands("exec")
        self.assertTrue(commands)
        self.assertTrue(all(" exec " in command for command in commands), commands)

    def test_mail_finds_the_local_and_the_hosted_inbox(self):
        commands = self._commands("mail")
        self.assertTrue(any("open mail" in command for command in commands), commands)
        self.assertTrue(any("--service mailpit" in command for command in commands), commands)

    def test_wait_returns_the_resumable_job_wait_recipe(self):
        commands = self._commands("wait")
        self.assertIn("job-status <id> --remote <R> --wait --follow-children",
                      " | ".join(commands))

    def test_intent_name_selects_its_group(self):
        payload = self._search("discover")
        self.assertTrue(payload["matches"])
        self.assertEqual({item["intent"] for item in payload["matches"]}, {"discover"})

    def test_human_output_is_one_copy_pasteable_line_per_recipe(self):
        result = _guide("--search", "stack", cwd=self.cwd)
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = result.stdout.splitlines()
        recipe = next(line for line in lines if "host stack list" in line)
        command, _, purpose = recipe.partition("  # ")
        self.assertTrue(command.split()[0].endswith("sb"), recipe)
        self.assertTrue(purpose)

    def test_no_match_exits_nonzero_with_a_hint(self):
        result = _guide("--search", "zzznotacommand", cwd=self.cwd)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertIn("without --search", result.stderr)


class GuideIntentGroupTests(unittest.TestCase):
    def test_json_keeps_existing_keys_and_adds_ordered_intents(self):
        result = _guide("--project-dir", ".", "--json", cwd=str(ROOT))
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        for key in ("mode", "project_kind", "skill", "commands", "command_catalog",
                    "command_catalog_exclusions", "mcp"):
            self.assertIn(key, payload)
        self.assertEqual([group["intent"] for group in payload["intents"]], INTENTS)
        grouped = {item["command"] for group in payload["intents"] for item in group["recipes"]}
        for item in payload["commands"]:
            self.assertIn(item["command"], grouped)

    def test_human_guide_prints_intent_headings_in_order(self):
        result = _guide("--project-dir", ".", cwd=str(ROOT))
        self.assertEqual(result.returncode, 0, result.stderr)
        headings = ["Discover / Inventory:", "Run Tests And Checks:", "Local Dev:", "Remote Jobs:", "Hosted Stacks:",
                    "Exec / Debug:", "Teardown:"]
        positions = [result.stdout.index(heading) for heading in headings]
        self.assertEqual(positions, sorted(positions))
        self.assertIn("host stack list --remote <R> --json", result.stdout)
        self.assertIn("job-status <id> --remote <R> --wait --follow-children", result.stdout)


class SandboxCliSkillBudgetTests(unittest.TestCase):
    def test_skill_stays_within_the_line_budget(self):
        text = (ROOT / ".agents/skills/sandbox-cli/SKILL.md").read_text()
        self.assertLessEqual(len(text.splitlines()), 150)
        self.assertIn("sb guide --search", text)

    def test_skill_doc_links_resolve(self):
        import re
        skill = ROOT / "skills/sandbox-cli/SKILL.md"
        links = re.findall(r"\]\((\.\./\.\./docs/[^)#]+)", skill.read_text())
        self.assertTrue(links)
        for link in links:
            with self.subTest(link=link):
                self.assertTrue((skill.parent / link).resolve().is_file())


if __name__ == "__main__":
    unittest.main()
