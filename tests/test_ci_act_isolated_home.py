"""``ci run --isolated``: act with an environment of its own, said in the result.

act reads flags from ``$HOME/.actrc`` and ``$XDG_CONFIG_HOME/act/actrc``,
registry logins from ``DOCKER_CONFIG`` and, with no GITHUB_TOKEN in its
secret file, asks ``gh auth token``. Checked live with act 0.2.97 on
xspeed-dev (2026-11-30), with a fake HOME, XDG config, Docker login and gh:
a plain run's job saw the .actrc and XDG options and got gh's token; an
--isolated run's job got none of them, and its result said
"isolation": "v1". A plain run is unchanged.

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

PARENT_ONLY = {"GH_TOKEN": "fixture-gh", "GITHUB_TOKEN": "fixture-env-token",
               "AWS_SECRET_ACCESS_KEY": "fixture-aws", "SSH_AUTH_SOCK": "/fixture/agent"}


class IsolatedEnvironmentTests(unittest.TestCase):
    def setUp(self):
        self.real = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="act-real-home-")))
        self.scratch = self.enterContext(tempfile.TemporaryDirectory(prefix="act-scratch-"))
        (self.real / ".docker").mkdir()
        (self.real / ".docker" / "config.json").write_text('{"auths": {"example.invalid": {}}}')
        (self.real / ".config" / "act").mkdir(parents=True)
        (self.real / ".config" / "act" / "actrc").write_text("--env FROM_XDG=1\n")
        (self.real / ".actrc").write_text("--env FROM_HOME=1\n")
        self.base = {"HOME": str(self.real), "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8",
                     "XDG_CONFIG_HOME": str(self.real / ".config"),
                     "DOCKER_CONFIG": str(self.real / ".docker"), **PARENT_ONLY}
        # act's list, narrowed to the entries under HOME so the host's own sockets do not decide.
        self.enterContext(patch.object(ci, "_ACT_SOCKETS", ("$HOME/.colima/docker.sock",
                                                            "$HOME/.docker/run/docker.sock")))

    def test_only_allow_listed_keys_and_empty_homes(self):
        env = ci._isolated_act_env(self.scratch, self.base)
        for key in PARENT_ONLY:
            self.assertNotIn(key, env)
        self.assertEqual(env["LANG"], "C.UTF-8")
        for key in ("HOME", "XDG_CONFIG_HOME", "DOCKER_CONFIG"):
            self.assertTrue(env[key].startswith(self.scratch), key)
            self.assertEqual(os.listdir(env[key]), [], key)
        self.assertEqual((env["GIT_CONFIG_GLOBAL"], env["GIT_CONFIG_NOSYSTEM"]), (os.devnull, "1"))
        self.assertEqual(env["XDG_CACHE_HOME"], str(self.real / ".cache"))
        gh = Path(env["PATH"].split(os.pathsep)[0]) / "gh"
        self.assertEqual(gh.read_text(), "#!/bin/sh\nexit 1\n")
        self.assertTrue(os.access(gh, os.X_OK))
        self.assertEqual(env["PATH"].split(os.pathsep)[1:], ["/usr/bin", "/bin"])

    def test_the_socket_under_home_becomes_docker_host_and_a_callers_own_is_kept(self):
        sock = self.real / ".docker" / "run" / "docker.sock"
        sock.parent.mkdir()
        sock.touch()
        self.assertEqual(ci._isolated_act_env(self.scratch, self.base)["DOCKER_HOST"], "unix://" + str(sock))
        own = ci._isolated_act_env(self.scratch, {**self.base, "DOCKER_HOST": "tcp://fixture:2376"})
        self.assertEqual(own["DOCKER_HOST"], "tcp://fixture:2376")

    def test_an_empty_cache_home_counts_as_unset(self):
        env = ci._isolated_act_env(self.scratch, {**self.base, "XDG_CACHE_HOME": ""})
        self.assertEqual(env["XDG_CACHE_HOME"], str(self.real / ".cache"))
        self.assertEqual(ci._isolated_act_env(self.scratch, {**self.base, "XDG_CACHE_HOME": "/fixture/cache"})["XDG_CACHE_HOME"],
                         "/fixture/cache")


def _run_cell(isolated, base):
    seen = {}

    def run(cmd, **kwargs):
        seen["cmd"], seen["env"] = cmd, kwargs.get("env")
        if kwargs.get("env"):
            seen["home_listing"] = os.listdir(kwargs["env"]["HOME"])
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    with tempfile.TemporaryDirectory() as root, \
            patch.dict(os.environ, base, clear=True), \
            patch.object(ci, "_core") as core, \
            patch.object(ci, "_act_binary", return_value="act"), \
            patch("sandbox.commands.ci.subprocess.run", side_effect=run):
        core.return_value.project_lock.return_value = nullcontext()
        result = ci._run_cell_with_act({"wordpress_port": 8197, "instance": "ci"},
                                       {"cell": {}, "job_id": "build"}, Path(root),
                                       Path(root) / "workflow.yml", Path(root) / "secrets.env",
                                       False, 30, ["--network=fixture"], isolated=isolated)
    return result, seen


class CellTests(unittest.TestCase):
    base = {"HOME": "/fixture/home", "PATH": "/usr/bin", **PARENT_ONLY}

    def test_an_isolated_cell_runs_act_in_a_scratch_environment_removed_after(self):
        result, seen = _run_cell(True, self.base)
        self.assertIs(result["isolated"], True)
        self.assertEqual(seen["home_listing"], [])
        self.assertNotIn("GH_TOKEN", seen["env"])
        self.assertFalse(os.path.exists(seen["env"]["HOME"]))
        self.assertEqual(seen["cmd"][-1], "--network=fixture")

    def test_a_plain_cell_is_unchanged(self):
        result, seen = _run_cell(False, self.base)
        self.assertNotIn("isolated", result)
        self.assertIsNone(seen["env"], "act inherits the caller's environment, as before")

    def test_the_result_says_isolation_only_when_every_cell_that_ran_was_isolated(self):
        ran = {"result": {"isolated": True}}
        self.assertEqual(ci._isolation_of(True, [ran, {"result": None}]), {"isolation": "v1"})
        self.assertEqual(ci._isolation_of(True, [ran, {"result": {"status": "failed"}}]), {})
        self.assertEqual(ci._isolation_of(True, []), {})
        self.assertEqual(ci._isolation_of(False, [ran]), {})


class _Stop(Exception):
    pass


class CommandTests(unittest.TestCase):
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

    def _secret_file(self, isolated, stdin=None):
        self.args.isolated = isolated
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

    def test_isolated_act_gets_an_empty_token_and_never_asks_gh(self):
        self.assertEqual(self._secret_file(True), {"GITHUB_TOKEN": ""})
        self.assertEqual(self._secret_file(True, {"GITHUB_TOKEN": "fixture-value"}), {"GITHUB_TOKEN": "fixture-value"})

    def test_a_plain_run_writes_no_token_it_was_not_given(self):
        self.assertEqual(self._secret_file(False), {})

    def test_a_bad_act_arg_is_refused_before_anything_runs(self):
        self.args.act_args = ["--network=ok", "-x"]
        with patch.object(ci, "_act_binary", side_effect=AssertionError("act")), \
                patch.object(ci, "die", side_effect=RuntimeError) as refusal:
            with self.assertRaises(RuntimeError):
                ci.cmd_ci({}, self.args)
        self.assertIn("--act-arg", refusal.call_args.args[0])

    def test_isolated_is_refused_for_a_remote_run_before_it_is_sent(self):
        self.args.remote, self.args.local, self.args.runtime, self.args.isolated = "fixture-server", False, "sandbox", True
        target = SimpleNamespace(kind="remote", remote_name="fixture-server", workspace_label="ci")
        selector = Mock()
        selector.resolve.return_value = target
        with patch("sandbox.application.context.durable_job_dependencies", return_value={"target_service": selector}), \
                patch.object(ci, "_run_remote_ci", side_effect=AssertionError("sent")), \
                patch.object(ci, "die", side_effect=RuntimeError) as refusal:
            with self.assertRaises(RuntimeError):
                ci.cmd_ci({}, self.args)
        self.assertIn("--isolated", refusal.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
