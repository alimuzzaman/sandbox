"""act runs with a HOME of its own and always gets a GITHUB_TOKEN key.

act reads flags from ``$HOME/.actrc`` and, when its secret file has no
GITHUB_TOKEN, asks ``gh auth token``. Checked live with act 0.2.97 on
xspeed-dev (2026-11-30): a fake ``.actrc`` in HOME reached the job, and a
fake ``gh`` gave ``github.token`` its value; with this change neither did.

Stdlib ``unittest`` only, no docker or act.
"""
from argparse import Namespace
from contextlib import nullcontext
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from sandbox.commands import ci


class ActEnvironmentTests(unittest.TestCase):
    def setUp(self):
        self.real = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="act-real-home-")))
        self.empty = self.enterContext(tempfile.TemporaryDirectory(prefix="act-empty-home-"))
        # act's list, narrowed to the entries under HOME so the host's own sockets do not decide.
        self.enterContext(patch.object(ci, "_ACT_SOCKETS", ("$HOME/.colima/docker.sock",
                                                            "$HOME/.docker/run/docker.sock")))

    def test_home_is_the_empty_folder_and_what_the_real_home_held_for_act_stays(self):
        sock = self.real / ".docker" / "run" / "docker.sock"
        sock.parent.mkdir(parents=True)
        sock.touch()
        env = ci._act_env(self.empty, {"HOME": str(self.real), "PATH": "/usr/bin"})
        self.assertEqual(env["HOME"], self.empty)
        self.assertEqual(env["DOCKER_HOST"], "unix://" + str(sock))
        self.assertEqual(env["XDG_CACHE_HOME"], str(self.real / ".cache"))
        self.assertEqual(env["PATH"], "/usr/bin")

    def test_a_callers_own_settings_are_kept(self):
        base = {"HOME": str(self.real), "DOCKER_HOST": "tcp://fixture:2375",
                "XDG_CACHE_HOME": "/fixture/cache", "XDG_CONFIG_HOME": "/fixture/config"}
        env = ci._act_env(self.empty, base)
        self.assertEqual((env["HOME"], env["DOCKER_HOST"], env["XDG_CACHE_HOME"], env["XDG_CONFIG_HOME"]),
                         (self.empty, "tcp://fixture:2375", "/fixture/cache", "/fixture/config"))
        self.assertEqual(base["HOME"], str(self.real), "the caller's mapping is not changed")

    def test_no_socket_under_home_sets_no_docker_host(self):
        self.assertNotIn("DOCKER_HOST", ci._act_env(self.empty, {"HOME": str(self.real)}))

    def test_a_cell_runs_act_with_an_empty_home_that_is_removed_after(self):
        seen = {}

        def run(cmd, **kwargs):
            home = kwargs["env"]["HOME"]
            seen["home"], seen["listing"] = home, os.listdir(home)
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        with patch.dict(os.environ, {"HOME": str(self.real), "PATH": "/usr/bin"}, clear=True), \
                patch.object(ci, "_core") as core, \
                patch.object(ci, "_act_binary", return_value="act"), \
                patch("sandbox.commands.ci.subprocess.run", side_effect=run):
            core.return_value.project_lock.return_value = nullcontext()
            result = ci._run_cell_with_act({"wordpress_port": 8197, "instance": "ci"},
                                           {"cell": {}, "job_id": "build"}, self.real,
                                           self.real / "workflow.yml", self.real / "secrets.env",
                                           False, 30)
        self.assertEqual(result["status"], "passed")
        self.assertNotEqual(seen["home"], str(self.real))
        self.assertEqual(seen["listing"], [])
        self.assertFalse(os.path.exists(seen["home"]))


class _Stop(Exception):
    pass


class ActSecretFileTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="act-secret-file-")))
        self.workflow = self.root / "fixture.yml"
        self.workflow.write_text("jobs: {}\n")
        self.args = Namespace(action="run", workflow=str(self.workflow), project_dir=str(self.root),
                              runtime="none", remote=None, local=True, json=True)
        plan = {"jobs": [{"id": "test", "cells": [{}], "steps": [], "secrets_needed": []}],
                "secrets_needed": []}
        core = SimpleNamespace(ConfigError=ValueError,
                               load_project_config=Mock(return_value={"root": str(self.root)}))
        self.enterContext(patch.object(ci, "_core", return_value=core))
        self.enterContext(patch.object(ci, "_plan_workflow", return_value=plan))
        self.enterContext(patch("sandbox.ci.workflow.preflight", return_value={"blocking": []}))

    def _secret_file(self, stdin=None):
        self.args.secrets_stdin = stdin is not None
        seen = {}

        def capture(resolved):
            seen.update(resolved)
            raise _Stop

        with patch.object(ci, "_run_remote_ci", side_effect=AssertionError("remote")), \
                patch.object(ci, "_act_binary", return_value="/fixture/act"), \
                patch.object(ci, "_runtime_secrets_needed", return_value=[]), \
                patch.object(ci, "_local_yaml", return_value={}), \
                patch.object(ci, "_read_stdin_secrets", return_value=dict(stdin or {})), \
                patch.object(ci, "_load_workflow", return_value={"jobs": {}}), \
                patch.object(ci, "_neutralize_workflow_for_safety", return_value=({"jobs": {}}, [])), \
                patch.object(ci, "_write_patched_workflow", return_value=self.root / "patched.yml"), \
                patch.object(ci, "_write_secrets_file", side_effect=capture):
            with self.assertRaises(_Stop):
                ci.cmd_ci({}, self.args)
        return seen

    def test_without_a_token_act_gets_an_empty_one_and_never_asks_gh(self):
        self.assertEqual(self._secret_file(), {"GITHUB_TOKEN": ""})

    def test_a_token_from_stdin_is_kept(self):
        self.assertEqual(self._secret_file({"GITHUB_TOKEN": "fixture-value", "OTHER": "x"}),
                         {"GITHUB_TOKEN": "fixture-value", "OTHER": "x"})


if __name__ == "__main__":
    unittest.main()
