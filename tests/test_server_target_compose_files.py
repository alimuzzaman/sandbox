"""Compose files of an exec target are checked through the real, redacting process runner."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from sandbox.hosting import server_target_selection as selection
from sandbox.hosting.server_target_selection import TargetRefusal
from sandbox.services.process import BoundedProcessRunner

GIT_ENV = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_OPTIONAL_LOCKS": "0",
           "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.test",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.test"}


@unittest.skipUnless(shutil.which("git"), "git is required")
class ComposeFilesThroughTheRealRunnerTests(unittest.TestCase):
    def setUp(self):
        self.source = Path(tempfile.mkdtemp(prefix="sb-compose-files-"))
        self.addCleanup(shutil.rmtree, self.source, ignore_errors=True)
        self.env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), **GIT_ENV}
        self.files = ["compose.yml", "deploy/sandbox/compose.native.yml", "deploy/composé.yml"]
        for relative in self.files:
            path = self.source / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"# {relative}\nservices: {{}}\n")
        for argv in (["git", "init", "-q"], ["git", "add", "-A"], ["git", "commit", "-q", "-m", "c"]):
            subprocess.run(argv, cwd=self.source, env=self.env, check=True, capture_output=True)
        self.calls = []

    def run_git(self, argv):
        # The runner inspect_server_exec_target uses: redaction on, as by default.
        self.calls.append(argv)
        return BoundedProcessRunner(max_output=65536, terminate_on_output_limit=True).run(
            tuple(argv), cwd=str(self.source), env=self.env, timeout=30)

    def test_two_committed_files_pass_in_two_git_processes(self):
        selection._verify_compose_files(self.run_git, self.source, self.files[:2])
        self.assertEqual(len(self.calls), 2)

    def test_a_quoted_path_falls_back_to_the_per_file_check(self):
        selection._verify_compose_files(self.run_git, self.source, self.files)
        self.assertGreater(len(self.calls), 2)

    def test_a_drifted_quoted_path_is_refused_by_the_per_file_check(self):
        (self.source / self.files[2]).write_text("changed\n")
        with self.assertRaises(TargetRefusal) as caught:
            selection._verify_compose_files(self.run_git, self.source, self.files)
        self.assertEqual(caught.exception.reason, "compose_file_drift")
        # target_reason drops a locator with characters it does not report.
        self.assertIn(caught.exception.locator, (None, self.files[2]))

    def test_a_changed_second_file_is_still_refused(self):
        (self.source / self.files[1]).write_text("changed\n")
        with self.assertRaises(TargetRefusal) as caught:
            selection._verify_compose_files(self.run_git, self.source, self.files[:2])
        self.assertEqual((caught.exception.reason, caught.exception.locator),
                         ("compose_file_drift", self.files[1]))

    def test_an_uncommitted_second_file_is_still_refused(self):
        extra = self.source / "deploy" / "extra.yml"
        extra.write_text("services: {}\n")
        with self.assertRaises(TargetRefusal) as caught:
            selection._verify_compose_files(self.run_git, self.source, ["compose.yml", "deploy/extra.yml"])
        self.assertEqual((caught.exception.reason, caught.exception.locator),
                         ("compose_file_uncommitted", "deploy/extra.yml"))


if __name__ == "__main__":
    unittest.main()
