"""`sb exec` resolves its instance through the real CLI entry, with no fakes in-process.

Regression: the Docker path called ``resolve_registered_instance`` on the legacy
``sandbox_core`` module, which does not define it, so every ``sb exec`` without
``--instance`` exited 2 with an AttributeError message.
"""
import json
import stat
import tempfile
import unittest
from pathlib import Path

from tests.subprocess_support import run_test_process

ROOT = Path(__file__).resolve().parents[1]

FAKE_DOCKER = """#!/bin/sh
printf '%s\\n' "$*" >> "$FAKE_DOCKER_LOG"
exit 0
"""


class ExecResolvesItsInstance(unittest.TestCase):
    def setUp(self):
        # The exec runs as a durable job whose runner may still write its record
        # while the directory is removed.
        directory = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(directory.cleanup)
        base = Path(directory.name).resolve()
        self.home = base / "home"
        self.project = base / "projects" / "demo"
        self.project.mkdir(parents=True)
        (self.project / "sandbox.config.json").write_text('{"slug": "demo"}')
        (self.home / "runtime").mkdir(parents=True)
        self.bin = base / "bin"
        self.bin.mkdir()
        docker = self.bin / "docker"
        docker.write_text(FAKE_DOCKER)
        docker.chmod(docker.stat().st_mode | stat.S_IXUSR)
        self.log = base / "docker.log"
        self.env = {
            "SANDBOX_HOME": str(self.home),
            "SANDBOX_PROJECT_ROOTS": str(base / "projects"),
            "SANDBOX_AUTO_UPDATE": "0",
            "FAKE_DOCKER_LOG": str(self.log),
            "DOCKER_HOST": "unix:///nonexistent/docker.sock",
            "PATH": f"{self.bin}:/usr/bin:/bin",
        }

    def run_exec(self):
        return run_test_process(
            [str(ROOT / "sb"), "exec", "--local", "--project-dir", str(self.project), "--", "true"],
            cwd=str(self.project), capture_output=True, text=True, check=False, env=self.env)

    def test_an_unregistered_project_gets_the_no_instance_refusal(self):
        result = self.run_exec()
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 2, output)
        self.assertNotIn("has no attribute", output)
        self.assertIn("no sandbox instance for project directory", output)

    def test_a_registered_project_reaches_its_compose_project(self):
        root = str(self.project)
        entry = {"instance": "demo", "root": root, "label": "default", "is_default": True,
                 "wordpress_port": 18080, "status": "running"}
        (self.home / "runtime" / "registry.json").write_text(json.dumps(
            {"version": 2, "instances": {f"{root}::default": entry}}))
        result = self.run_exec()
        output = result.stdout + result.stderr
        self.assertNotIn("has no attribute", output)
        self.assertNotIn("no sandbox instance", output)
        self.assertTrue(self.log.exists(), output)
        # The launch got past instance resolution: it asks Compose about the instance's project.
        self.assertIn("compose -p sandbox-demo ", self.log.read_text(), output)


if __name__ == "__main__":
    unittest.main()
