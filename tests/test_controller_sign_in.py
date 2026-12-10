"""A stack this controller applied signs in like a server stack (decision 0011).

The panel's "WordPress admin" button and `sb host login-url` read the stack
record and its rendered manifest, then run magic_login's two execs on the
remote over SSH. Nothing from applies takes part: no host state, target lock,
manifest validation or Compose inputs.
"""
from __future__ import annotations

import io
import json
import shlex
import subprocess
import unittest
from argparse import Namespace
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

import sandbox.core._hosting as hosting
import sandbox.core._remote as remote
from sandbox.commands import hosting as command
from sandbox.hosting import magic_login, panel_access, stack_registry
from tests import test_magic_login as ml
from tests.test_magic_login import AUTOLOGIN, CONTAINER, Docker

ENTRY = {"name": "srv", "ssh": "op@srv.example.test", "provisioned": True}
APPLY_ONLY = "apply evidence is not read by sign-in"


class OverSSH:
    """`ssh_process` that runs each command on a fake docker, as the remote shell would split it."""

    def __init__(self, docker):
        self.docker, self.commands = docker, []

    def __call__(self, entry, command_line, *, input_data=None, timeout=30):
        assert entry is ENTRY, entry
        self.commands.append((command_line, input_data, timeout))
        return self.docker(shlex.split(command_line), input=input_data, env={})


class ControllerSignInTests(unittest.TestCase):
    registry = ml.MagicLoginTests.registry

    def setUp(self):
        ml.MagicLoginTests.setUp(self)
        self.real_ssh_process = remote.ssh_process
        self.docker = Docker(ps=CONTAINER + "\n")
        self.ssh = OverSSH(self.docker)
        for target, name, value in (
                (remote, "ssh_process", self.ssh),
                (remote, "get_remote", lambda name, **_: ENTRY if name == "srv" else None),
                # What the old path read; touching any of it fails the test.
                (hosting, "validate_manifest", AssertionError(APPLY_ONLY)),
                (hosting, "load_host_state", AssertionError(APPLY_ONLY)),
                (command, "_with_host_writer_lock", AssertionError(APPLY_ONLY)),
                (command, "_issue_host_autologin", AssertionError(APPLY_ONLY))):
            kwargs = {"side_effect": value} if isinstance(value, Exception) else {"new": value}
            patcher = patch.object(target, name, **kwargs)
            patcher.start()
            self.addCleanup(patcher.stop)

    def use(self, registry):
        patcher = patch.object(stack_registry, "read", return_value=registry)
        patcher.start()
        self.addCleanup(patcher.stop)
        return registry

    def test_ssh_runner_sends_one_quoted_command_and_the_stdin(self):
        runner = magic_login.ssh_runner(ENTRY)
        runner(["docker", "exec", "-i", CONTAINER, "php", "-r", "echo 'a b';"], input=b"plugin",
               env={"IGNORED": "1"}, capture_output=True, timeout=7, check=False)
        line, data, timeout = self.ssh.commands[0]
        self.assertEqual(shlex.split(line)[-1], "echo 'a b';")
        self.assertEqual((data, timeout), (b"plugin", 7))

    def test_panel_sign_in_runs_magic_login_over_ssh_without_apply_state(self):
        self.use(self.registry(extra=""))
        with patch.object(magic_login.time, "time", return_value=1_000_000):
            result = panel_access.sign_in("srv", "demo")
        # Panel links live 120 s, as on the server panel.
        self.assertEqual(result["expires_at"], 1_000_000 + magic_login.PANEL_TTL_SECONDS)
        self.assertTrue(result["url"].startswith("https://wp-demo.example.test/wp-login.php?sandbox_autologin=1#"))
        token = result["url"].split("#", 1)[1]
        self.assertEqual((result["one_time"], result["user"]), (True, "xsadmin"))
        ps, install, register = (shlex.split(line) for line, _, _ in self.ssh.commands)
        self.assertIn("label=com.docker.compose.project=sandbox-host-demo-app-sandbox", ps)
        self.assertEqual(install[:4], ["docker", "exec", "-i", CONTAINER])
        self.assertEqual(register[:4], ["docker", "exec", "--user", "33:33"])
        for line, _, _ in self.ssh.commands:
            self.assertNotIn(token, line)
            self.assertNotIn("compose", line.replace("com.docker.compose", ""))

    def test_panel_refuses_a_private_stack_and_an_unprovisioned_remote_before_any_exec(self):
        self.use(self.registry(extra="    share: {hostname: share-demo.example.test, private: true}\n"))
        with self.assertRaises(magic_login.SignInError) as caught:
            panel_access.sign_in("srv", "demo")
        self.assertEqual(caught.exception.code, magic_login.PRIVATE)
        self.use(self.registry(extra=""))
        with patch.object(remote, "get_remote", return_value={"provisioned": False}), \
                self.assertRaises(panel_access.SignInUnavailable) as unavailable:
            panel_access.sign_in("srv", "demo")
        self.assertEqual(unavailable.exception.code, "sign_in_remote_unavailable")
        self.assertEqual(self.ssh.commands, [])

    def test_controller_availability_is_the_sign_in_read(self):
        stack = {"source": "controller", "remote": "srv", "slug": "demo"}
        for extra, block, code in (("", AUTOLOGIN, "sign_in_available"),
                                   ("    share: {private: true, hostname: share-demo.example.test}\n", AUTOLOGIN,
                                    "sign_in_private_route"),
                                   ("", "", "sign_in_not_declared")):
            with self.subTest(code=code):
                status = panel_access.sign_in_availability(stack, self.registry(block=block, extra=extra), {})
                self.assertEqual((status["available"], status["code"]), (code == "sign_in_available", code))
        status = panel_access.sign_in_availability(stack, {"stacks": {}}, {})
        self.assertEqual(status["code"], "sign_in_stack_unknown")

    def args(self, **overrides):
        values = dict(action="login-url", remote="srv", name="demo", target=None, environment=None,
                      project_dir=None, confirm=True, json=True, here=False, ttl_seconds=None,
                      permanent=False, service=None, email=None, save_email=False, list_links=False,
                      revoke=None, uses=None, token_sha256=None)
        values.update(overrides)
        return Namespace(**values)

    def run_login_url(self, args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            try:
                command._cmd_host(None, args)
                code = 0
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue(), err.getvalue()

    def test_login_url_for_a_controller_stack_mints_over_ssh_without_apply_state(self):
        self.use(self.registry())
        code, out, err = self.run_login_url(self.args(ttl_seconds=300))
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertTrue(payload["ok"])
        self.assertEqual((payload["name"], payload["target"], payload["user"]),
                         ("demo", "demo-app/sandbox", "xsadmin"))
        self.assertIn("#", payload["url"])
        self.assertEqual(len(self.ssh.commands), 3)

    def test_login_url_keeps_its_confirm_and_durable_job_rules(self):
        self.use(self.registry())
        code, out, _ = self.run_login_url(self.args(confirm=False))
        self.assertEqual((code, json.loads(out)["code"]), (1, "confirmation_required"))
        with patch.dict("os.environ", {"SANDBOX_DURABLE_JOB_ID": "j"}):
            code, out, _ = self.run_login_url(self.args())
        self.assertEqual((code, json.loads(out)["code"]), (1, "job_output_refused"))
        self.assertEqual(self.ssh.commands, [])

    def test_login_url_names_the_sign_in_refusal(self):
        self.use(self.registry())
        self.docker.ps = ""
        code, out, _ = self.run_login_url(self.args())
        self.assertEqual((code, json.loads(out)["code"]), (1, magic_login.NOT_RUNNING))

    def test_login_url_refuses_a_private_stack_before_any_exec(self):
        self.use(self.registry(extra="    share: {hostname: share-demo.example.test, private: true}\n"))
        code, out, _ = self.run_login_url(self.args())
        self.assertEqual((code, json.loads(out)["code"]), (1, magic_login.PRIVATE))
        self.assertEqual(self.ssh.commands, [])

    def test_login_url_on_a_non_private_share_stack_mints_a_wordpress_link(self):
        # The old path answered login_entry_required: a share block declares a login service.
        self.use(self.registry(extra="    share: {hostname: share-demo.example.test, agent_mint: true}\n"))
        code, out, err = self.run_login_url(self.args())
        self.assertEqual(code, 0, err)
        self.assertTrue(json.loads(out)["url"].startswith("https://wp-demo.example.test/wp-login.php"))

    def test_login_url_names_a_missing_or_unprovisioned_remote(self):
        self.use(self.registry())
        for entry, says in ((None, "no remote named 'srv'"), ({"provisioned": False}, "not provisioned")):
            with self.subTest(entry=entry), patch.object(remote, "get_remote", return_value=entry):
                code, out, _ = self.run_login_url(self.args())
            payload = json.loads(out)
            self.assertEqual((code, payload["code"]), (1, "host_remote_unavailable"))
            self.assertIn(says, payload["error"])
        self.assertEqual(self.ssh.commands, [])

    def test_confirm_is_checked_before_the_stack_is_read(self):
        self.use(self.registry())
        (self.stacks / "demo" / "sandbox.hosting.yml").write_text("project: [")
        code, out, _ = self.run_login_url(self.args(confirm=False))
        self.assertEqual((code, json.loads(out)["code"]), (1, "confirmation_required"))

    def test_a_registration_ssh_cannot_use_refuses_with_a_code(self):
        self.use(self.registry())
        with patch.object(remote, "ssh_process", side_effect=ValueError("tailnet_ssh_target_unavailable")):
            code, out, _ = self.run_login_url(self.args())
        self.assertEqual((code, json.loads(out)["code"]), (1, magic_login.DOCKER_UNAVAILABLE))

    def test_ssh_runner_keeps_text_and_bytes_modes_on_the_real_transport(self):
        seen = []

        def fake_run(args, **options):
            seen.append(options)
            output = (CONTAINER + "\n") if options.get("text") else b"sandbox-sign-in-owner 33:33"
            return subprocess.CompletedProcess(args, 0, output, "" if options.get("text") else b"")
        with patch.object(remote, "ssh_process", self.real_ssh_process), \
                patch.object(remote, "_ensure_ssh_control_dir"), \
                patch.object(remote, "ssh_command_args", lambda target, line, multiplex: ["ssh", line]), \
                patch.object(remote.subprocess, "run", side_effect=fake_run):
            runner = magic_login.ssh_runner(ENTRY)
            listed = runner(["docker", "ps"], env={}, capture_output=True, text=True, timeout=20, check=False)
            execed = runner(["docker", "exec", "-i", CONTAINER, "php"], input=b"plugin", env={},
                            capture_output=True, timeout=90, check=False)
            empty = runner(["docker", "exec", CONTAINER, "php"], input=b"", env={},
                           capture_output=True, timeout=90, check=False)
        self.assertEqual(listed.stdout.split(), [CONTAINER])
        self.assertTrue(seen[0]["text"])
        self.assertEqual(seen[0]["stdin"], subprocess.DEVNULL)
        self.assertEqual((seen[1]["text"], seen[1]["input"]), (False, b"plugin"))
        self.assertEqual((seen[2]["text"], seen[2]["input"]), (False, b""))
        self.assertIsInstance(execed.stdout, bytes)
        self.assertIsInstance(empty.stdout, bytes)

    def test_a_joined_tailnet_remote_keeps_the_server_path(self):
        self.use(self.registry())
        joined = {**ENTRY, "joined": True, "control_transport": "tailscale"}
        from sandbox.hosting import server_login_url
        with patch.object(remote, "get_remote", return_value=joined), \
                patch.object(server_login_url, "run_from_controller") as server_path:
            code, _, err = self.run_login_url(self.args())
        self.assertEqual(code, 0, err)
        server_path.assert_called_once()
        self.assertEqual(self.ssh.commands, [])

    def test_other_login_url_requests_keep_the_target_path(self):
        self.use(self.registry())
        for overrides in ({"permanent": True}, {"service": "share"}, {"list_links": True},
                          {"project_dir": "/checkout"}, {"name": "unrecorded"}):
            with self.subTest(overrides=overrides):
                self.assertFalse(command._login_url_for_controller_stack(self.args(**overrides), ENTRY))
        self.use(self.registry(block=""))
        self.assertFalse(command._login_url_for_controller_stack(self.args(), ENTRY))
        self.assertEqual(self.ssh.commands, [])


class FallbackDurableJobTests(unittest.TestCase):
    """The target path (--project-dir, unrecorded targets) refuses inside a durable job too."""

    def test_a_one_time_link_on_the_target_path_never_lands_in_job_output(self):
        from contextlib import ExitStack
        from types import SimpleNamespace
        from tests.test_host_autologin_permanent import target
        for case in ({}, {"service": "share"}):
            with self.subTest(case=case), ExitStack() as stack:
                args = SimpleNamespace(action="login-url", permanent=False, confirm=True, remote="fixture-remote",
                                       project_dir=".", environment="development", image_action=None,
                                       json=True, ttl_seconds=None, **case)
                stack.enter_context(patch.dict(command.os.environ, {"SANDBOX_DURABLE_JOB_ID": "job-123"}))
                stack.enter_context(patch.object(hosting, "validate_manifest", return_value=target()))
                stack.enter_context(patch.object(command.remote, "get_remote", return_value={"provisioned": True}))
                stack.enter_context(patch.object(hosting, "load_host_state", return_value={}))
                stack.enter_context(patch.object(command, "host_target", return_value={"provisioned": True}))
                writer = stack.enter_context(patch.object(command, "_with_host_writer_lock"))
                generic = stack.enter_context(patch.object(command, "_cmd_host_login_link"))
                err = io.StringIO()
                stack.enter_context(redirect_stdout(io.StringIO()))
                stack.enter_context(redirect_stderr(err))
                with self.assertRaises(SystemExit):
                    command.cmd_host({}, args)
                writer.assert_not_called()
                generic.assert_not_called()
                self.assertIn("durable job", err.getvalue())


if __name__ == "__main__":
    unittest.main()
