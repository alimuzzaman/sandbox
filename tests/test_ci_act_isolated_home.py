"""``ci run --isolated``: act with an environment of its own, said in the result.

act reads flags from ``$XDG_CONFIG_HOME/act/actrc`` (``$XDG_CONFIG_DIRS``
when it cannot make that folder), ``$HOME/.actrc`` and ``./.actrc``, registry
logins and credential helpers from ``DOCKER_CONFIG`` and PATH and, with no
GITHUB_TOKEN in its secret file, asks ``gh auth token``. Checked live with
act 0.2.97 on xspeed-dev (2026-11-30), with a fake HOME, XDG config,
./.actrc, Docker login and gh: a plain run's job saw all three actrc options,
gh's token and /var/run/docker.sock; an --isolated run's job saw none of
them, and its result said "isolation": "v1"; with DOCKER_HOST=tcp://... the
cell was refused and the result said no isolation; --act-arg=--privileged
was refused before anything ran. A plain run is unchanged.

Stdlib ``unittest`` only, no docker or act.
"""
from argparse import Namespace
from contextlib import nullcontext
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from sandbox.commands import ci

PARENT_ONLY = {"GH_TOKEN": "fixture-gh", "GITHUB_TOKEN": "fixture-env-token",
               "AWS_SECRET_ACCESS_KEY": "fixture-aws", "SSH_AUTH_SOCK": "/fixture/agent",
               "DOCKER_CERT_PATH": "/fixture/certs", "DOCKER_TLS_VERIFY": "1",
               "XDG_CONFIG_DIRS": "/fixture/xdg"}


class IsolatedEnvironmentTests(unittest.TestCase):
    def setUp(self):
        self.real = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="act-real-home-")))
        self.scratch = self.enterContext(tempfile.TemporaryDirectory(prefix="act-scratch-"))
        (self.real / ".docker").mkdir()
        (self.real / ".docker" / "config.json").write_text('{"auths": {"example.invalid": {}}}')
        (self.real / ".config" / "act").mkdir(parents=True)
        (self.real / ".config" / "act" / "actrc").write_text("--env FROM_XDG=1\n")
        (self.real / ".actrc").write_text("--env FROM_HOME=1\n")
        self.tools = self.real / "tools"
        self.tools.mkdir()
        (self.tools / "docker-credential-fixture").touch()
        self.sock = self.real / ".docker" / "run" / "docker.sock"
        self.sock.parent.mkdir()
        self.sock.touch()
        self.base = {"HOME": str(self.real), "PATH": f"{self.tools}:/usr/bin:/bin", "LANG": "C.UTF-8",
                     "XDG_CONFIG_HOME": str(self.real / ".config"),
                     "DOCKER_CONFIG": str(self.real / ".docker"), **PARENT_ONLY}
        # act's list, narrowed to the entries under HOME so the host's own sockets do not decide.
        self.enterContext(patch.object(ci, "_ACT_SOCKETS", ("$HOME/.colima/docker.sock",
                                                            "$HOME/.docker/run/docker.sock")))

    def test_only_allow_listed_keys_and_empty_homes(self):
        env = ci._isolated_act_env(self.scratch, self.base)
        for key in PARENT_ONLY:
            if key != "XDG_CONFIG_DIRS":
                self.assertNotIn(key, env)
        self.assertEqual(env["LANG"], "C.UTF-8")
        for key in ("HOME", "XDG_CONFIG_HOME", "XDG_CONFIG_DIRS", "DOCKER_CONFIG"):
            self.assertTrue(env[key].startswith(self.scratch), key)
        self.assertEqual(os.listdir(env["HOME"]), [])
        self.assertEqual(os.listdir(env["XDG_CONFIG_DIRS"]), [], "no /etc/xdg/act/actrc to fall back on")
        self.assertEqual(Path(env["XDG_CONFIG_HOME"], "act", "actrc").read_text(), "", "an act config, empty")
        self.assertEqual(os.listdir(env["XDG_CONFIG_HOME"]), ["act"])
        self.assertEqual(json.loads(Path(env["DOCKER_CONFIG"], "config.json").read_text()),
                         {"auths": {}, "credsStore": "", "credHelpers": {}})
        self.assertEqual(os.listdir(env["DOCKER_CONFIG"]), ["config.json"])
        self.assertEqual((env["GIT_CONFIG_GLOBAL"], env["GIT_CONFIG_NOSYSTEM"]), (os.devnull, "1"))
        self.assertEqual(env["XDG_CACHE_HOME"], str(self.real / ".cache"))
        self.assertEqual(env["PATH"].split(os.pathsep)[1:], [str(self.tools), "/usr/bin", "/bin"])

    def test_gh_and_every_docker_credential_helper_answer_nothing(self):
        env = ci._isolated_act_env(self.scratch, self.base)
        bin_dir = Path(env["PATH"].split(os.pathsep)[0])
        for name in ("gh", "docker-credential-fixture", "docker-credential-desktop",
                     "docker-credential-secretservice", "docker-credential-pass", "docker-credential-ecr-login"):
            stub = bin_dir / name
            self.assertEqual(stub.read_text(), "#!/bin/sh\nexit 1\n", name)
            self.assertTrue(os.access(stub, os.X_OK), name)

    def test_only_a_local_socket_becomes_docker_host(self):
        self.assertEqual(ci._isolated_act_env(self.scratch, self.base)["DOCKER_HOST"], "unix://" + str(self.sock))
        own = ci._isolated_act_env(self.scratch, {**self.base, "DOCKER_HOST": "unix:///fixture/docker.sock"})
        self.assertEqual(own["DOCKER_HOST"], "unix:///fixture/docker.sock")
        for remote in ("tcp://fixture:2376", "ssh://fixture", "fd://", "unix://relative.sock"):
            with self.assertRaises(ci.IsolationError, msg=remote):
                ci._isolated_act_env(self.scratch, {**self.base, "DOCKER_HOST": remote})
        self.sock.unlink()
        with self.assertRaises(ci.IsolationError):
            ci._isolated_act_env(self.scratch, self.base)

    def test_an_empty_cache_home_counts_as_unset(self):
        env = ci._isolated_act_env(self.scratch, {**self.base, "XDG_CACHE_HOME": ""})
        self.assertEqual(env["XDG_CACHE_HOME"], str(self.real / ".cache"))
        self.assertEqual(ci._isolated_act_env(self.scratch, {**self.base, "XDG_CACHE_HOME": "/fixture/cache"})["XDG_CACHE_HOME"],
                         "/fixture/cache")


def _run_cell(isolated, base, act_args=("--network=fixture",)):
    seen = {}

    def run(cmd, **kwargs):
        seen["cmd"], seen["env"], seen["cwd"] = cmd, kwargs.get("env"), kwargs.get("cwd")
        if kwargs.get("env"):
            seen["home_listing"] = os.listdir(kwargs["env"]["HOME"])
            seen["cwd_listing"] = os.listdir(kwargs["cwd"])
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
                                       False, 30, list(act_args), isolated=isolated)
        seen["root"] = root
    return result, seen


class CellTests(unittest.TestCase):
    base = {"HOME": "/fixture/home", "PATH": "/usr/bin", **PARENT_ONLY, "DOCKER_HOST": "unix:///fixture/docker.sock"}

    def test_an_isolated_cell_runs_act_in_a_scratch_environment_removed_after(self):
        result, seen = _run_cell(True, self.base)
        self.assertIs(result["isolated"], True)
        self.assertEqual(seen["home_listing"], [])
        self.assertNotIn("GH_TOKEN", seen["env"])
        self.assertFalse(os.path.exists(seen["env"]["HOME"]))
        # An empty folder of its own, so no ./.actrc; the workspace comes by --directory.
        self.assertEqual(seen["cwd_listing"], [])
        self.assertNotEqual(seen["cwd"], seen["root"])
        self.assertEqual(seen["cmd"][seen["cmd"].index("--directory") + 1], seen["root"])
        for flag in ("-W", "--secret-file"):
            self.assertTrue(os.path.isabs(seen["cmd"][seen["cmd"].index(flag) + 1]), flag)
        # No Docker socket in a job, last so no option before it decides.
        self.assertEqual(seen["cmd"][-2:], ["--network=fixture", "--container-daemon-socket=-"])

    def test_an_isolated_cell_adds_the_socket_option_by_itself(self):
        _, seen = _run_cell(True, self.base, act_args=())
        self.assertEqual(seen["cmd"][-1], "--container-daemon-socket=-")

    def test_a_cell_that_cannot_be_isolated_does_not_run(self):
        result, seen = _run_cell(True, {**self.base, "DOCKER_HOST": "tcp://fixture:2376"})
        self.assertEqual(result["status"], "failed")
        self.assertIn("local Docker socket", result["error"])
        self.assertNotIn("isolated", result)
        self.assertNotIn("cmd", seen, "act was not run")
        self.assertEqual(ci._isolation_of(True, [{"result": result}]), {})

    def test_a_plain_cell_is_unchanged(self):
        result, seen = _run_cell(False, self.base)
        self.assertNotIn("isolated", result)
        self.assertIsNone(seen["env"], "act inherits the caller's environment, as before")
        self.assertEqual(seen["cwd"], seen["root"])
        self.assertNotIn("--container-daemon-socket=-", seen["cmd"])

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

    def test_act_arg_takes_only_what_miu_sends(self):
        for arg in ("--container-daemon-socket=-", "--container-options-policy=allow", "--network=miu-ci",
                    "--network=miu-ci.2", "--no-cache-server"):
            self.assertIsNone(ci._act_arg_problem(arg), arg)
        for arg in ("--secret=X", "--secret-file=/x", "--env=A=1", "--env-file=/x", "--var=A=1",
                    "--var-file=/x", "--bind", "--volume=/:/host", "--container-options=--privileged",
                    "--privileged", "--container-cap-add=SYS_ADMIN", "--network=host", "--network=container:x",
                    "--network", "--network=", "--network=a b", "--container-daemon-socket=unix:///var/run/docker.sock",
                    "--container-options-policy=open", "--no-cache-server=1", "--no-cache-server=", "-P", "--directory=/",
                    "--network=miu-ci\n--privileged"):
            self.assertIsNotNone(ci._act_arg_problem(arg), arg)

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
