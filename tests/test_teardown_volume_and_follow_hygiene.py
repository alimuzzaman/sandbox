"""Teardown hygiene: a removed follow leaves no clones, disposable containers leave no volumes.

A follow's ``work/<name>`` goes with it (never through a symlink, never under
a running attempt). Hosted stack destroy and one-shot exec containers drop the
anonymous volumes an image ``VOLUME`` creates; ``sb down`` keeps the
instance's data and ``sb instance delete`` removes it.
"""
import ast
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from sandbox.core import _docker  # noqa: E402
from sandbox.hosting import destroy  # noqa: E402
from sandbox.hosting.follow.spec import FollowError  # noqa: E402
from sandbox.hosting.follow.store import FollowStore, empty_state  # noqa: E402


class FollowWorkRemovalTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.store = FollowStore(self.base / "follow")
        self.store.ensure()

    def declare(self, name="xsn"):
        self.store.write({"name": name, "repos": [], "state": empty_state()})
        clone = self.store.repo_dir(name, "hub")
        (clone / ".git" / "objects").mkdir(parents=True)
        (clone / "README").write_text("x")
        return clone

    def remove(self, name="xsn"):
        # The order `host follow remove` uses, under the follow's lock.
        with self.store.lock(name):
            self.store.delete(name)
            return self.store.remove_work(name)

    def test_removing_a_follow_removes_its_record_and_its_clones(self):
        self.declare()
        self.declare("other")
        self.assertEqual(self.remove(), "removed")
        self.assertIsNone(self.store.read("xsn"))
        self.assertFalse(self.store.work_dir("xsn").exists())
        self.assertTrue(self.store.repo_dir("other", "hub").exists())  # another follow keeps its clones
        self.assertEqual(self.store.names(), ["other"])

    def test_an_absent_work_directory_is_not_an_error(self):
        self.store.write({"name": "xsn", "repos": [], "state": empty_state()})
        self.assertEqual(self.remove(), "absent")
        self.assertEqual(self.store.remove_work("xsn"), "absent")  # safe to rerun
        self.assertIsNone(self.store.read("xsn"))

    def test_a_symlinked_work_directory_is_never_followed(self):
        outside = self.base / "outside"
        outside.mkdir()
        (outside / "keep.txt").write_text("x")
        self.store.work_dir("xsn").symlink_to(outside)
        self.assertEqual(self.store.remove_work("xsn"), "kept:unsafe_path")
        self.assertTrue((outside / "keep.txt").exists())
        self.assertTrue(self.store.work_dir("xsn").is_symlink())

    def test_a_symlinked_work_root_is_never_followed(self):
        outside = self.base / "outside"
        (outside / "xsn").mkdir(parents=True)
        (outside / "xsn" / "keep.txt").write_text("x")
        (self.store.root / "work").rmdir()
        (self.store.root / "work").symlink_to(outside)
        self.assertEqual(self.store.remove_work("xsn"), "kept:unsafe_path")
        self.assertTrue((outside / "xsn" / "keep.txt").exists())

    def test_a_name_that_escapes_the_work_root_is_refused(self):
        for name in ("../follows", "..", "a/b", ""):
            with self.assertRaises(FollowError):
                self.store.remove_work(name)
        self.assertTrue(self.store.follows.is_dir())

    def test_a_file_in_place_of_the_work_directory_is_kept(self):
        self.store.work_dir("xsn").write_text("not a clone")
        self.assertEqual(self.store.remove_work("xsn"), "kept:not_a_directory")
        self.assertTrue(self.store.work_dir("xsn").is_file())

    def test_a_running_attempt_keeps_the_clones(self):
        clone = self.declare()
        with self.store.apply_lock("xsn") as acquired:
            self.assertTrue(acquired)
            self.assertEqual(self.store.remove_work("xsn"), "kept:attempt_running")
        self.assertTrue(clone.exists())
        self.assertEqual(self.store.remove_work("xsn"), "removed")

    def test_read_only_directories_a_prepare_step_left_are_removed(self):
        clone = self.declare()
        cache = clone / "pkg" / "mod" / "example.com@v1"
        cache.mkdir(parents=True)
        (cache / "go.mod").write_text("module example.com\n")
        cache.chmod(0o555)
        cache.parent.chmod(0o555)
        self.addCleanup(lambda: [path.chmod(0o755) for path in (cache.parent, cache) if path.exists()])
        self.assertEqual(self.store.remove_work("xsn"), "removed")
        self.assertFalse(self.store.work_dir("xsn").exists())

    def test_a_symlink_inside_the_clones_is_removed_not_followed(self):
        clone = self.declare()
        outside = self.base / "outside"
        outside.mkdir()
        (outside / "keep.txt").write_text("x")
        (clone / "link").symlink_to(outside)
        self.assertEqual(self.store.remove_work("xsn"), "removed")
        self.assertTrue((outside / "keep.txt").exists())
        self.assertEqual(stat.S_IMODE(os.stat(outside).st_mode) & stat.S_IWUSR, stat.S_IWUSR)


class DisposableTeardownVolumeTests(unittest.TestCase):
    def test_hosted_stack_destroy_removes_anonymous_and_labelled_volumes(self):
        name = destroy.compose_name("site", "sandbox")
        command = destroy._remote_teardown_command(
            name, destroy._paths("/home/u/sandbox", "site", "sandbox"), remove_source=True)
        label = f"label=com.docker.compose.project={name}"
        self.assertIn(f"docker ps -aq --filter {label} | xargs -r docker rm -f -v", command)
        self.assertIn(f"docker ps -aq --filter label=com.docker.compose.project=sandbox-hostside-site-sandbox "
                      "| xargs -r docker rm -f -v", command)
        self.assertIn(f"docker volume ls -q --filter {label} | xargs -r docker volume rm", command)
        self.assertNotIn("compose down", command)
        # Every container removal in the command drops its anonymous volumes.
        self.assertEqual(command.count("docker rm -f"), command.count("docker rm -f -v"))

    def test_exec_container_removal_drops_anonymous_volumes(self):
        calls = []

        def fake_exec_docker(*args, **_kwargs):
            calls.append(args)
            return SimpleNamespace(returncode=0, stdout="", stderr="", termination_reason=None)

        container = "a" * 64
        with patch.object(_docker, "exec_docker", fake_exec_docker):
            outcome = _docker.exec_remove_containers([container])
        self.assertEqual(outcome, {"removed": [container], "failed": []})
        self.assertEqual(calls, [("rm", "-f", "-v", container)])


def _compose_calls(path: Path) -> list[tuple[str, ...]]:
    """The literal string arguments of each ``compose(...)`` call and Compose argv tuple."""
    found = []
    for node in ast.walk(ast.parse(path.read_text())):
        values = None
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "compose":
            values = node.args
        elif isinstance(node, ast.Tuple) and node.elts and isinstance(node.elts[0], ast.Constant) \
                and node.elts[0].value == "run":
            values = node.elts
        if values:
            found.append(tuple(item.value for item in values
                               if isinstance(item, ast.Constant) and isinstance(item.value, str)))
    return found


class ComposeCallAuditTests(unittest.TestCase):
    def test_every_one_shot_compose_run_in_the_docker_core_is_removed_after(self):
        runs = [call for call in _compose_calls(ROOT / "sandbox" / "core" / "_docker.py")
                if call[:1] == ("run",) and len(call) > 1]
        self.assertGreaterEqual(len(runs), 3)
        for call in runs:
            self.assertIn("--rm", call, call)

    def test_sb_down_keeps_volumes_and_instance_delete_removes_them(self):
        downs = [call for call in _compose_calls(ROOT / "sandbox" / "commands" / "lifecycle.py")
                 if call[:1] == ("down",)]
        self.assertTrue(downs)
        for call in downs:
            self.assertNotIn("-v", call)
            self.assertNotIn("--volumes", call)
        deletes = [call for call in _compose_calls(ROOT / "sandbox" / "commands" / "instances_cmd.py")
                   if call[:1] == ("down",)]
        self.assertTrue(deletes)
        for call in deletes:
            self.assertIn("-v", call)


if __name__ == "__main__":
    unittest.main()
