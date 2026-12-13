"""Feedback 6e9eb390: concurrent job starts from one project raced ``git init``."""
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path

from sandbox.core import _remote


def path_without_flock(path: str, tools: Path) -> str:
    """``path`` with each folder that has ``flock`` replaced by links to its other programs.

    Linux keeps flock next to sh and git, so dropping the folder drops those too.
    """
    parts = []
    for index, part in enumerate(path.split(os.pathsep)):
        if Path(part, "flock").exists():
            links = tools / str(index)
            links.mkdir()
            for program in Path(part).iterdir():
                if program.name != "flock":
                    (links / program.name).symlink_to(program)
            part = str(links)
        parts.append(part)
    return os.pathsep.join(parts)


class DeployRepoInitRaceTests(unittest.TestCase):
    def run_init(self, target: str, *, env=None) -> subprocess.CompletedProcess:
        return subprocess.run(["sh", "-c", _remote.deploy_repo_init_command(target)],
                              capture_output=True, text=True, timeout=120, env=env)

    def parent_repo_case(self, env_for):
        """A failed init under a parent repository must not touch that repository."""
        with tempfile.TemporaryDirectory() as root:
            subprocess.run(["git", "init", "-q", root], check=True)
            target = Path(root) / "sandbox" / "deploy-src" / "demo"
            target.mkdir(parents=True)
            target.chmod(0o555)
            try:
                result = self.run_init(str(target), env=env_for(root))
            finally:
                target.chmod(0o755)
            self.assertNotEqual(result.returncode, 0)
            parent = subprocess.run(["git", "-C", root, "config", "--get", "receive.denyCurrentBranch"],
                                    capture_output=True, text=True)
            self.assertEqual(parent.stdout.strip(), "")

    @unittest.skipIf(os.geteuid() == 0, "root ignores the read-only folder")
    def test_without_flock_a_parent_repository_is_never_changed(self):
        with tempfile.TemporaryDirectory() as tools:
            path = path_without_flock(os.environ["PATH"], Path(tools))
            self.assertIsNone(shutil.which("flock", path=path))
            self.parent_repo_case(lambda _root: {"HOME": _root, "PATH": path})

    @unittest.skipIf(os.geteuid() == 0, "root ignores the read-only folder")
    def test_with_flock_a_failed_init_fails(self):
        with tempfile.TemporaryDirectory() as tools:
            fake = Path(tools, "flock")
            fake.write_text("#!/bin/sh\nexit 0\n")
            fake.chmod(0o755)
            self.parent_repo_case(lambda _root: {"HOME": _root,
                                                 "PATH": tools + os.pathsep + os.environ["PATH"]})

    def test_concurrent_inits_of_one_new_repo_all_succeed(self):
        for _round in range(5):
            with tempfile.TemporaryDirectory() as root:
                target = str(Path(root) / "deploy-src" / "demo")
                results = [None] * 4

                def start(index):
                    results[index] = self.run_init(target)
                threads = [threading.Thread(target=start, args=(i,)) for i in range(4)]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join()
                for result in results:
                    self.assertEqual(result.returncode, 0, result.stderr)
                config = subprocess.run(["git", "-C", target, "config", "--get",
                                         "receive.denyCurrentBranch"],
                                        capture_output=True, text=True, check=True)
                self.assertEqual(config.stdout.strip(), "ignore")

    def test_an_existing_repo_is_left_as_it_is(self):
        with tempfile.TemporaryDirectory() as root:
            target = str(Path(root) / "demo")
            self.assertEqual(self.run_init(target).returncode, 0)
            head = Path(target, ".git", "HEAD").read_text()
            self.assertEqual(self.run_init(target).returncode, 0)
            self.assertEqual(Path(target, ".git", "HEAD").read_text(), head)

    def test_the_target_path_is_quoted(self):
        command = _remote.deploy_repo_init_command("/srv/a b/deploy-src/x;rm")
        self.assertIn("'/srv/a b/deploy-src/x;rm'", command)


if __name__ == "__main__":
    unittest.main()
