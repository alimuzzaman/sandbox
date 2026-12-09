"""Feedback 6e9eb390: concurrent job starts from one project raced ``git init``."""
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path

from sandbox.core import _remote


class DeployRepoInitRaceTests(unittest.TestCase):
    def run_init(self, target: str) -> subprocess.CompletedProcess:
        return subprocess.run(["sh", "-c", _remote.deploy_repo_init_command(target)],
                              capture_output=True, text=True, timeout=120)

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
