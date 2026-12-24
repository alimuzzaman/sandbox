"""Files a container left as another user do not stop the next run of a workspace."""
from __future__ import annotations

import errno
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from sandbox.workspaces import checkout
from sandbox.workspaces.checkout import (
    WorkspaceMaterializationError, materialize, plan_materialization,
)

READY = patch("sandbox.core._docker.docker_daemon_preflight", return_value={"ok": True})


class ForeignFilesTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.source, self.workspace = self.root / "source", self.root / "workspace"
        self.source.mkdir()
        (self.source / "app.txt").write_text("new")
        materialize(plan_materialization(self.source, self.workspace))
        (self.workspace / "node_modules").mkdir()
        self.blocked = True

    def rename(self, src, dst, **kwargs):
        if self.blocked and src == "node_modules":
            raise PermissionError(errno.EACCES, "Permission denied", src)
        return os.rename(src, dst, **kwargs)

    def test_a_refused_publication_takes_the_files_back_and_publishes(self):
        asked = []

        def reclaim(path, **_kwargs):
            asked.append(path)
            self.blocked = False
            return True

        with patch.object(checkout, "reclaim_ownership", reclaim, create=True):
            materialize(plan_materialization(self.source, self.workspace), publish_rename=self.rename)
        self.assertEqual(asked, [self.workspace])
        self.assertEqual((self.workspace / "app.txt").read_text(), "new")
        self.assertEqual([p.name for p in self.root.iterdir() if ".staging-" in p.name], [])

    def test_the_refusal_stands_when_the_files_cannot_be_taken_back(self):
        with patch.object(checkout, "reclaim_ownership", return_value=False, create=True), \
                self.assertRaises(WorkspaceMaterializationError) as caught:
            materialize(plan_materialization(self.source, self.workspace), publish_rename=self.rename)
        self.assertEqual(caught.exception.detail["entry"], "node_modules")
        self.assertEqual((self.workspace / "app.txt").read_text(), "new")


class ReclaimTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name).resolve() / "workspace"
        (self.path / "deep").mkdir(parents=True)
        (self.path / "deep" / "file").write_text("x")
        self.calls, self.engine, self.mounts = [], '["name=apparmor"]', ""
        self.volumes = "null\n"

    def run_docker(self, argv, **_kwargs):
        self.calls.append(argv)
        output = {"info": self.engine, "ps": self.mounts, "volume": self.volumes}.get(argv[1], "sha256:abc\n")
        return SimpleNamespace(returncode=0, stdout=output, stderr="")

    def reclaim(self, path=None, *, uid=None, run=None):
        """As user ``uid``: another one than the files' owner makes them foreign."""
        from sandbox.workspaces import ownership
        with READY, patch.object(ownership.os, "geteuid", return_value=os.getuid() + 1 if uid is None else uid):
            return ownership.reclaim_ownership(path or self.path, run=run or self.run_docker)

    def test_the_container_sees_only_the_workspace_and_may_only_chown(self):
        self.assertTrue(self.reclaim())
        argv = self.calls[-1]
        self.assertEqual([argv[i + 1] for i, word in enumerate(argv) if word == "--mount"],
                         [f"type=bind,src={self.path},dst=/workspace,bind-recursive=disabled"])
        self.assertEqual([argv[i + 1] for i, word in enumerate(argv) if word == "--cap-add"],
                         ["CHOWN", "DAC_READ_SEARCH"])
        for option, value in (("--network", "none"), ("--cap-drop", "ALL"), ("--pull", "never"),
                              ("--security-opt", "no-new-privileges")):
            self.assertEqual(argv[argv.index(option) + 1], value)
        self.assertFalse({"-v", "--volume", "--privileged", "-L", "-H", "sudo"} & set(argv))
        self.assertEqual(argv[argv.index("-exec") + 1:argv.index("-exec") + 3], ["chown", "-h"])
        self.assertIn("-xdev", argv)

    def test_an_engine_whose_root_is_not_the_hosts_repairs_nothing(self):
        for engine in ('["name=seccomp","name=rootless"]', '["name=userns"]'):
            self.engine = engine
            self.assertFalse(self.reclaim(), engine)
        self.assertNotIn("run", [argv[1] for argv in self.calls])

    def test_files_a_container_still_mounts_are_left_alone(self):
        link = self.path.parent / "link"
        link.symlink_to(self.path)
        for mounts in (f"{self.path}\n", f"data,{self.path}/deep\n", f"volume\n{link}/deep\n"):
            self.mounts = mounts
            self.assertFalse(self.reclaim(), mounts)
        self.assertNotIn("run", [argv[1] for argv in self.calls])
        self.mounts = f"volume,{self.path}-other\n{self.path.parent}/else\n"
        self.assertTrue(self.reclaim())

    def test_a_folder_above_the_workspace_counts_as_a_mount_of_it(self):
        for mounts in (f"{self.path.parent}\n", "data,/\n"):
            self.mounts = mounts
            self.assertFalse(self.reclaim(), mounts)

    def test_a_named_volume_that_is_a_folder_of_the_workspace_counts(self):
        self.mounts = "data,other\n"
        for device in (self.path, self.path / "deep", self.path.parent):
            self.volumes = f'null\n{{"device":"{device}","o":"bind","type":"none"}}\n'
            self.assertFalse(self.reclaim(), device)
        self.assertIn(["docker", "volume", "inspect", "--format", "{{json .Options}}", "data", "other"], self.calls)
        self.volumes = f'null\n{{"device":"{self.path}-other","o":"bind"}}\n{{"device":"overlay"}}\n'
        self.assertTrue(self.reclaim())

    def test_a_volume_that_cannot_be_looked_up_stops_the_repair(self):
        self.mounts = "gone\n"
        self.assertFalse(self.reclaim(run=lambda argv, **kwargs: SimpleNamespace(
            returncode=1, stdout="", stderr="") if argv[1] == "volume" else self.run_docker(argv, **kwargs)))
        self.assertNotIn("run", [argv[1] for argv in self.calls])

    def test_moved_files_count_as_used_where_they_were_mounted(self):
        from sandbox.workspaces import ownership
        self.mounts = f"{self.path.parent}/before/data\n"
        with READY, patch.object(ownership.os, "geteuid", return_value=os.getuid() + 1):
            self.assertFalse(ownership.reclaim_ownership(
                self.path, workspace=self.path.parent / "before", run=self.run_docker))

    def test_nothing_runs_without_a_foreign_file(self):
        self.assertFalse(self.reclaim(uid=os.getuid()))
        self.assertEqual(self.calls, [])

    def test_a_symlink_is_neither_followed_nor_taken_as_the_workspace(self):
        link = self.path.parent / "link"
        link.symlink_to(self.path)
        self.assertFalse(self.reclaim(link))
        self.assertEqual(self.calls, [])

        outside = self.path.parent / "outside"
        outside.mkdir()
        (outside / "file").write_text("x")
        seen, scandir = [], os.scandir
        (self.path / "out").symlink_to(outside)
        with patch.object(os, "scandir", lambda path: seen.append(str(path)) or scandir(path)):
            self.assertFalse(self.reclaim(uid=os.getuid()))
        self.assertEqual(sorted(seen), [str(self.path), str(self.path / "deep")])

    def test_no_local_image_or_a_failed_container_is_no_repair(self):
        self.assertFalse(self.reclaim(run=lambda *_a, **_k: SimpleNamespace(returncode=1, stdout="", stderr="")))
        self.assertFalse(self.reclaim(
            run=lambda argv, **_k: SimpleNamespace(returncode=int(argv[1] == "run"), stdout="", stderr="")))


if __name__ == "__main__":
    unittest.main()
