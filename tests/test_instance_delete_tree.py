"""`sb instance delete` removes an instance's directories or says it could not (feedback 32f2ed1a)."""
from __future__ import annotations

import inspect
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from sandbox.commands import instances_cmd


class RemoveInstanceTree(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.root, True)
        self.path = self.root / "wp-x"
        (self.path / "wp-content").mkdir(parents=True)

    def remove(self, *, platform="linux", sudo_removes=False):
        """Run the helper with rmtree refused, as for www-data files; return (result, sudo argv)."""
        calls, real_rmtree = [], shutil.rmtree

        def run(argv, **kwargs):
            calls.append(argv)
            if sudo_removes:
                real_rmtree(argv[-1])
            return subprocess.CompletedProcess(argv, 0 if sudo_removes else 1, "", "")

        with mock.patch.object(instances_cmd.shutil, "rmtree", side_effect=PermissionError(13, "denied")), \
                mock.patch.object(instances_cmd.shutil, "which", return_value="/usr/bin/sudo"), \
                mock.patch.object(instances_cmd.subprocess, "run", side_effect=run), \
                mock.patch.object(sys, "platform", platform):
            return instances_cmd._remove_instance_tree(self.path), calls

    def test_plain_removal_needs_no_sudo(self):
        with mock.patch.object(instances_cmd.subprocess, "run") as run:
            self.assertTrue(instances_cmd._remove_instance_tree(self.path))
        run.assert_not_called()
        self.assertFalse(self.path.exists())

    def test_files_the_user_cannot_unlink_go_through_non_interactive_sudo(self):
        removed, calls = self.remove(sudo_removes=True)
        self.assertTrue(removed)
        self.assertEqual(calls, [["sudo", "-n", "timeout", "-k", "1", "120", "rm", "-rf",
                                  "--one-file-system", "--", str(self.path)]])

    def test_a_tree_left_behind_is_reported(self):
        removed, _calls = self.remove(sudo_removes=False)
        self.assertFalse(removed)
        self.assertTrue(self.path.exists())

    def test_a_symlinked_parent_still_gets_the_sudo_retry(self):
        home = self.root / "home-link"
        home.symlink_to(self.root)
        real = self.path
        self.path = home / "wp-x"
        removed, calls = self.remove(sudo_removes=True)
        self.assertTrue(removed)
        self.assertEqual(calls[0][-1], str(real))

    def test_no_sudo_off_linux_or_for_a_symlink(self):
        removed, calls = self.remove(platform="darwin")
        self.assertEqual((removed, calls), (False, []))
        link = self.root / "link"
        link.symlink_to(self.path)
        self.path = link
        removed, calls = self.remove()
        self.assertEqual((removed, calls), (False, []))

    def test_delete_reports_leftovers_instead_of_ignoring_errors(self):
        source = inspect.getsource(instances_cmd._cmd_instance)
        self.assertNotIn("rmtree(path, ignore_errors=True)", source)
        leftover = source.index("if leftover:")
        self.assertLess(source.index("_remove_instance_tree(path)"), leftover)
        self.assertLess(leftover, source.index("ok(f\"Instance '{name}' deleted.\")"))


if __name__ == "__main__":
    unittest.main()
