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
        self.runtime = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.runtime, True)
        self.path = self.runtime / "wp-x"
        (self.path / "wp-content").mkdir(parents=True)
        runtime = mock.patch.object(instances_cmd, "RUNTIME_DIR", self.runtime)
        runtime.start()
        self.addCleanup(runtime.stop)

    def remove(self, path=None, *, name="x", platform="linux", sudo_removes=False):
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
            return instances_cmd._remove_instance_tree(path or self.path, sudo_name=name), calls

    def test_plain_removal_needs_no_sudo(self):
        with mock.patch.object(instances_cmd.subprocess, "run") as run:
            self.assertTrue(instances_cmd._remove_instance_tree(self.path, sudo_name="x"))
        run.assert_not_called()
        self.assertFalse(self.path.exists())

    def test_the_docroot_goes_through_non_interactive_sudo(self):
        removed, calls = self.remove(sudo_removes=True)
        self.assertTrue(removed)
        self.assertEqual(calls, [["sudo", "-n", "timeout", "-k", "1", "120", "rm", "-rf",
                                  "--one-file-system", "--", str(self.path)]])

    def test_a_tree_left_behind_is_reported(self):
        removed, _calls = self.remove(sudo_removes=False)
        self.assertFalse(removed)
        self.assertTrue(self.path.exists())

    def test_sudo_never_sees_a_path_outside_the_guard(self):
        link = self.runtime / "wp-y"
        link.symlink_to(self.path)
        runtime_link = self.runtime.parent / f"{self.runtime.name}-link"
        runtime_link.symlink_to(self.runtime)
        self.addCleanup(runtime_link.unlink)
        (self.runtime / "snapshots" / "x").mkdir(parents=True)
        cases = {
            "the folder is a symlink": (link, "y"),
            "a parent is a symlink": (runtime_link / "wp-x", "x"),
            "dot-dot": (self.runtime / "wp-x" / ".." / "wp-x", "x"),
            "the runtime root itself": (self.runtime, "x"),
            "another instance's docroot": (self.path, "z"),
            "not a docroot": (self.runtime / "snapshots" / "x", "x"),
            "no registered name": (self.path, None),
            "an invalid name": (self.runtime / "wp-../x", "../x"),
        }
        for label, (path, name) in cases.items():
            with self.subTest(label):
                self.assertIsNone(instances_cmd._sudo_removable_wp_dir(path, name))
                _removed, calls = self.remove(path, name=name)
                self.assertEqual(calls, [])

    def test_no_sudo_off_linux(self):
        removed, calls = self.remove(platform="darwin")
        self.assertEqual((removed, calls), (False, []))

    def test_delete_reports_leftovers_and_limits_sudo_to_the_docroot(self):
        source = inspect.getsource(instances_cmd._cmd_instance)
        self.assertNotIn("rmtree(path, ignore_errors=True)", source)
        self.assertIn("sudo_name = name if path == wp_dir(name) else None", source)
        leftover = source.index("if leftover:")
        self.assertLess(source.index("_remove_instance_tree(path, sudo_name=sudo_name)"), leftover)
        self.assertLess(leftover, source.index("ok(f\"Instance '{name}' deleted.\")"))


if __name__ == "__main__":
    unittest.main()
