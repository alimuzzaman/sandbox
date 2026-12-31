"""CLI error contracts for remote job commands and the CLI venv bootstrap.

Each failure here used to reach the caller as a raw Python traceback or as
a generic transport error: a non-git ``--project-dir``, an SSH or remote-home
timeout, cancelling a finished remote job, and concurrent first ``sb`` calls
racing to create ``.cli-venv``.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tests.subprocess_support import run_test_process

ROOT = Path(__file__).resolve().parents[1]
CAPABILITIES = ["job.exec", "job.execution-policy.v1", "job.acceptance-receipt.v1",
                "job.source-content.v1"]


def _tempdir(test: unittest.TestCase) -> Path:
    handle = tempfile.TemporaryDirectory()
    test.addCleanup(handle.cleanup)
    return Path(handle.name)


class NonGitProjectDirTests(unittest.TestCase):
    def test_cli_refuses_non_git_project_dir_with_one_json_envelope(self):
        base = _tempdir(self)
        project = base / "non-git"
        project.mkdir()
        home = base / "sandbox-home"
        home.mkdir()
        result = run_test_process(
            [sys.executable, str(ROOT / "sb"), "job-start", "--remote", "absent-remote",
             "--project-dir", str(project), "--json", "--", "true"],
            env={"SANDBOX_HOME": str(home), "SANDBOX_AUTO_UPDATE": "0"},
            cwd=str(ROOT), capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertNotIn("Traceback", result.stdout + result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["code"], "source_not_git_checkout")
        self.assertEqual(payload["project_dir"], str(project))
        self.assertFalse(payload["retryable"])
        self.assertEqual(payload["status"], "refused")
        self.assertEqual(payload["bytes_transferred"], 0)
        self.assertIn("git init", payload["hint"])

    def test_refusal_names_the_supplied_directory_not_the_resolved_ancestor(self):
        from sandbox.commands.jobs_runtime import cmd_job_start
        project = _tempdir(self) / "child"
        project.mkdir()
        args = SimpleNamespace(project_dir=str(project), remote="vps", local=False,
                               json=True, command=["--", "true"])
        output = StringIO()
        with patch("sandbox.commands.jobs_runtime.durable_job_dependencies") as deps, \
                redirect_stdout(output), self.assertRaises(SystemExit):
            cmd_job_start(None, args)
        deps.assert_not_called()  # refused before target resolution or SSH
        payload = json.loads(output.getvalue())
        self.assertEqual(payload["project_dir"], str(project))

    def test_transport_checks_source_before_the_real_deploy_runs(self):
        from sandbox.transports.remote_jobs import (RemoteJobSourceNotGitCheckout,
                                                    RemoteJobTransport)
        project = _tempdir(self)
        calls = []

        def deploy(*args, **kwargs):
            calls.append(args)
            return {}
        deploy.requires_git_checkout = True
        transport = RemoteJobTransport(deploy=deploy, ssh_run=lambda *a, **k: None,
                                       remote_lookup=lambda _name: {})
        with self.assertRaises(RemoteJobSourceNotGitCheckout) as raised:
            transport._deploy({"provisioned": True}, str(project))
        self.assertEqual(calls, [])
        payload = raised.exception.to_payload(remote="vps", operation="exec")
        self.assertEqual(payload["code"], "source_not_git_checkout")
        self.assertFalse(payload["retryable"])
        self.assertEqual(payload["detail"]["project_dir"], str(project))
        self.assertIsNone(raised.exception.__context__)

    def test_deploy_raising_the_typed_refusal_is_mapped_not_leaked(self):
        from sandbox.core._remote import SourceNotGitCheckout
        from sandbox.transports.remote_jobs import (RemoteJobSourceNotGitCheckout,
                                                    RemoteJobTransport)

        def deploy(_remote, root, **_kwargs):
            raise SourceNotGitCheckout(root)
        transport = RemoteJobTransport(deploy=deploy, ssh_run=lambda *a, **k: None,
                                       remote_lookup=lambda _name: {})
        with self.assertRaises(RemoteJobSourceNotGitCheckout):
            transport._deploy({"provisioned": True}, "/srv/project")

    def test_current_branch_raises_the_typed_refusal(self):
        from sandbox.core._remote import SourceNotGitCheckout, current_branch
        project = _tempdir(self)
        with self.assertRaises(SourceNotGitCheckout) as raised:
            current_branch(project, allow_detached=True)
        self.assertIsInstance(raised.exception, RuntimeError)
        self.assertEqual(raised.exception.project_dir, str(project))

    def test_git_checkout_with_a_commit_passes(self):
        from sandbox.core._remote import git_environment, require_git_checkout
        project = _tempdir(self)
        env = git_environment(overrides={
            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"})
        for argv in (["git", "init", "-q"], ["git", "commit", "-q", "--allow-empty", "-m", "x"]):
            run_test_process(argv, env=dict(env), cwd=str(project), check=True,
                             capture_output=True)
        require_git_checkout(project)  # no exception


class RemoteTimeoutTests(unittest.TestCase):
    def _transport(self, *, ssh_run=None, remote_sb_path=None):
        from sandbox.transports.remote_jobs import RemoteJobTransport
        return RemoteJobTransport(
            deploy=lambda *_a, **_k: {},
            ssh_run=ssh_run or (lambda *_a, **_k: SimpleNamespace(returncode=0, stdout="{}")),
            remote_lookup=lambda _name: {"provisioned": True, "capabilities": CAPABILITIES},
            **({"remote_sb_path": remote_sb_path} if remote_sb_path else {}),
        )

    @staticmethod
    def _ssh_timeout(*_args, **_kwargs):
        raise subprocess.TimeoutExpired(["ssh", "host", "/private/secret-path/sb"], 25)

    @staticmethod
    def _home_timeout(_remote):
        from sandbox.core._remote import RemoteHomeResolutionTimeout
        raise RemoteHomeResolutionTimeout(15)

    def test_ssh_timeout_is_typed_retryable_and_command_free(self):
        from sandbox.transports.remote_jobs import RemoteSshTimeout
        with self.assertRaises(RemoteSshTimeout) as raised:
            self._transport(ssh_run=self._ssh_timeout).control("r", ["job-status", "a" * 32])
        payload = raised.exception.to_payload(remote="r", operation="job-status")
        self.assertEqual(payload["code"], "remote_ssh_timeout")
        self.assertTrue(payload["retryable"])
        self.assertNotIn("secret-path", json.dumps(payload))
        self.assertIsNone(raised.exception.__context__)

    def test_home_resolution_timeout_is_typed_for_control_calls(self):
        from sandbox.transports.remote_jobs import RemoteHomeTimeout
        with self.assertRaises(RemoteHomeTimeout) as raised:
            self._transport(remote_sb_path=self._home_timeout).cancel("r", "a" * 32)
        self.assertEqual(raised.exception.code, "remote_home_resolution_timeout")
        self.assertTrue(raised.exception.retryable)

    def test_status_reports_home_timeout_as_unreachable(self):
        result = self._transport(remote_sb_path=self._home_timeout).status("r", "a" * 32)
        self.assertEqual(result["code"], "remote_home_resolution_timeout")
        self.assertEqual(result["health"], "unreachable")

    def test_deploy_home_timeout_is_typed(self):
        from sandbox.core._remote import RemoteHomeResolutionTimeout
        from sandbox.transports.remote_jobs import RemoteHomeTimeout, RemoteJobTransport

        def deploy(*_a, **_k):
            raise RemoteHomeResolutionTimeout(15)
        transport = RemoteJobTransport(deploy=deploy, ssh_run=lambda *a, **k: None,
                                       remote_lookup=lambda _name: {})
        with self.assertRaises(RemoteHomeTimeout):
            transport._deploy({"provisioned": True}, "/srv/project")

    def _patched_transport(self, **methods):
        class Transport:
            def __init__(self, **_kwargs):
                pass
        for name, method in methods.items():
            setattr(Transport, name, method)
        return patch("sandbox.transports.remote_jobs.RemoteJobTransport", Transport)

    def _run_cli(self, command, args):
        output = StringIO()
        with redirect_stdout(output), redirect_stderr(StringIO()), \
                self.assertRaises(SystemExit) as raised:
            command(None, args)
        self.assertEqual(raised.exception.code, 1)
        return json.loads(output.getvalue().strip().splitlines()[-1])

    def test_job_status_json_exits_nonzero_on_timeout(self):
        from sandbox.commands.jobs_runtime import cmd_job_status
        transport = self._transport(remote_sb_path=self._home_timeout)
        args = SimpleNamespace(remote="vps", job_id="a" * 32, job_id_option=None, json=True)
        with self._patched_transport(status=lambda _self, *a, **k: transport.status(*a, **k)):
            payload = self._run_cli(cmd_job_status, args)
        self.assertEqual(payload["code"], "remote_home_resolution_timeout")

    def test_job_output_json_reports_ssh_timeout(self):
        from sandbox.commands.jobs_runtime import cmd_job_output
        transport = self._transport(ssh_run=self._ssh_timeout)
        args = SimpleNamespace(remote="vps", job_id="a" * 32, job_id_option=None, json=True,
                               max_bytes=65536, wait_seconds=0, follow=False, stream="stdout",
                               cursor=None, tail_bytes=None, encoding="utf-8")
        with self._patched_transport(
                read_output=lambda _self, *a, **k: transport.read_output(*a, **k)):
            payload = self._run_cli(cmd_job_output, args)
        self.assertEqual(payload["code"], "remote_ssh_timeout")
        self.assertTrue(payload["retryable"])

    def test_job_cancel_json_reports_ssh_timeout(self):
        from sandbox.commands.jobs_runtime import cmd_job_cancel
        transport = self._transport(ssh_run=self._ssh_timeout)
        args = SimpleNamespace(remote="vps", job_id="a" * 32, force=False, json=True)
        with self._patched_transport(cancel=lambda _self, *a, **k: transport.cancel(*a, **k)):
            payload = self._run_cli(cmd_job_cancel, args)
        self.assertEqual(payload["code"], "remote_ssh_timeout")

    def test_job_start_maps_a_raw_timeout_below_the_transport(self):
        from sandbox.commands.jobs_runtime import cmd_job_start
        target = SimpleNamespace(kind="remote", project_root="/project", remote_name="vps",
                                 workspace_label="default", runtime_policy={},
                                 sources={"identity": "project:cli"})

        def submit(_self, _submission):
            raise subprocess.TimeoutExpired(["ssh", "/private/secret-path"], 30)
        args = SimpleNamespace(project_dir="/project", remote="vps", local=False, json=True,
                               command=["--", "true"])
        with patch("sandbox.core._remote.require_git_checkout"), \
                patch("sandbox.commands.jobs_runtime.durable_job_dependencies", return_value={
                    "target_service": SimpleNamespace(resolve=lambda _request: target)}), \
                self._patched_transport(submit=submit):
            payload = self._run_cli(cmd_job_start, args)
        self.assertEqual(payload["code"], "remote_ssh_timeout")
        self.assertTrue(payload["retryable"])
        self.assertNotIn("secret-path", json.dumps(payload))


class CancelTerminalTests(unittest.TestCase):
    TERMINAL_STDOUT = json.dumps({
        "ok": False, "code": "already_terminal", "job_id": "a" * 32,
        "operation": "job-cancel", "retryable": False, "status": "terminal",
        "error": "job already finished; nothing to cancel"})

    def test_transport_keeps_the_remote_typed_terminal_code(self):
        from sandbox.transports.remote_jobs import RemoteJobAlreadyTerminal, RemoteJobTransport
        transport = RemoteJobTransport(
            deploy=lambda *_a, **_k: {},
            ssh_run=lambda *_a, **_k: SimpleNamespace(
                returncode=1, stdout=self.TERMINAL_STDOUT + "\n", stderr=""),
            remote_lookup=lambda _name: {"provisioned": True, "capabilities": CAPABILITIES},
            remote_sb_path=lambda _remote: "/srv/sandbox/sb-src/sb",
        )
        with self.assertRaises(RemoteJobAlreadyTerminal) as raised:
            transport.cancel("r", "a" * 32)
        self.assertFalse(raised.exception.retryable)
        self.assertEqual(raised.exception.code, "already_terminal")

    def test_cli_reports_already_terminal_for_a_typed_remote_answer(self):
        """Feedback 3bbdff04: the remote's JSON refusal text does not end in the
        code, so only the typed code identifies the terminal outcome."""
        from sandbox.commands.jobs_runtime import cmd_job_cancel
        from sandbox.transports.remote_jobs import RemoteJobTransportError

        class Transport:
            def __init__(self, **_kwargs):
                pass

            def cancel(self, *_a, **_k):
                error = RemoteJobTransportError(
                    "remote job control operation failed: job already finished; nothing to cancel")
                error.remote_code = "already_terminal"
                raise error
        args = SimpleNamespace(remote="vps", job_id="f" * 32, force=False, json=True)
        output = StringIO()
        with patch("sandbox.transports.remote_jobs.RemoteJobTransport", Transport), \
                redirect_stdout(output), self.assertRaises(SystemExit):
            cmd_job_cancel(None, args)
        payload = json.loads(output.getvalue())
        self.assertEqual(payload["code"], "already_terminal")
        self.assertEqual(payload["status"], "terminal")
        self.assertFalse(payload["retryable"])

    def test_other_control_failures_still_propagate(self):
        from sandbox.transports.remote_jobs import (RemoteJobAlreadyTerminal,
                                                    RemoteJobTransport, RemoteJobTransportError)
        transport = RemoteJobTransport(
            deploy=lambda *_a, **_k: {},
            ssh_run=lambda *_a, **_k: SimpleNamespace(
                returncode=1, stdout='{"ok": false, "code": "job_not_found"}\n', stderr=""),
            remote_lookup=lambda _name: {"provisioned": True, "capabilities": CAPABILITIES},
            remote_sb_path=lambda _remote: "/srv/sandbox/sb-src/sb",
        )
        with self.assertRaises(RemoteJobTransportError) as raised:
            transport.cancel("r", "a" * 32)
        self.assertNotIsInstance(raised.exception, RemoteJobAlreadyTerminal)
        self.assertEqual(raised.exception.remote_code, "job_not_found")


_BOOTSTRAP_CHILD = r'''
import os, sys, time, types
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import sandbox.core._config as config

base = Path(sys.argv[2])
events = base / "events.log"
config.CLI_VENV = base / ".cli-venv"
config.ROOT = base
config._is_cli_process = lambda: True


def log(event):
    with open(events, "a", encoding="ascii") as handle:
        handle.write(event + "\n")


def check_call(argv, **_k):
    if argv[1:3] == ["-m", "venv"]:
        target = Path(argv[3])
        target.mkdir()  # FileExistsError (EEXIST) when two creators race
        time.sleep(0.3)
        (target / "bin").mkdir()
        python = target / "bin" / "python"
        python.write_text("#!/bin/sh\n")
        python.chmod(0o755)
        log("venv")
        return 0
    if "pip" in argv and "install" in argv:
        if not (config.CLI_VENV / "bin" / "python").exists():
            raise RuntimeError("pip ran against a removed venv")
        log("pip")
        time.sleep(0.3)
        return 0
    raise AssertionError(argv)


config.subprocess.check_call = check_call
config.subprocess.run = lambda argv, **_k: types.SimpleNamespace(returncode=0, stdout="", stderr="")


def execv(path, argv):
    if not os.access(path, os.X_OK):
        raise SystemExit(3)
    log("exec")
    raise SystemExit(0)


config.os.execv = execv
config.bootstrap_cli_dependencies()
'''


class CliVenvBootstrapLockTests(unittest.TestCase):
    def test_four_concurrent_cold_bootstraps_create_and_install_once(self):
        base = _tempdir(self)
        (base / "requirements-cli.txt").write_text("pyyaml\n", encoding="ascii")
        child = base / "child.py"
        child.write_text(_BOOTSTRAP_CHILD, encoding="utf-8")
        results = [None] * 4

        def run(index):
            results[index] = run_test_process(
                [sys.executable, str(child), str(ROOT), str(base)],
                capture_output=True, text=True, timeout=60)
        threads = [threading.Thread(target=run, args=(index,)) for index in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        for result in results:
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn("Traceback", result.stderr)
            self.assertNotIn("File exists", result.stderr)
        events = (base / "events.log").read_text(encoding="ascii").split()
        self.assertEqual(events.count("venv"), 1, events)
        self.assertEqual(events.count("pip"), 1, events)
        self.assertEqual(events.count("exec"), 4, events)
        self.assertTrue((base / ".cli-venv" / ".requirements-cli.sha256").is_file())
        self.assertTrue((base / ".cli-venv.lock").is_file())


class CliVenvLockFastPathTests(unittest.TestCase):
    """A converged venv never touches the lock; a root-owned lock is not fatal."""

    def venv(self, *, ready: bool) -> Path:
        import hashlib
        base = _tempdir(self)
        manifest = base / "requirements-cli.txt"
        manifest.write_text("pyyaml\n", encoding="ascii")
        python = base / ".cli-venv" / "bin" / "python"
        python.parent.mkdir(parents=True)
        python.write_text("#!/bin/sh\n")
        python.chmod(0o755)
        stamp = hashlib.sha256(manifest.read_bytes()).hexdigest() if ready else "stale"
        (base / ".cli-venv" / ".requirements-cli.sha256").write_text(stamp + "\n")
        return base

    def patched(self, base: Path):
        import sandbox.core._config as config
        return [patch.object(config, "CLI_VENV", base / ".cli-venv"),
                patch.object(config, "ROOT", base),
                patch.object(config, "_is_cli_process", lambda: True)]

    def enter(self, patches):
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

    def test_converged_venv_never_opens_the_lock_file(self):
        import sandbox.core._config as config
        base = self.venv(ready=True)
        self.enter(self.patched(base))
        real_open = config.os.open

        def guarded_open(path, *args, **kwargs):
            if str(path).endswith(".cli-venv.lock"):
                raise AssertionError("the fast path opened the lock file")
            return real_open(path, *args, **kwargs)

        with patch.object(config.os, "open", guarded_open), \
                patch.object(config.os, "execv", side_effect=SystemExit(0)) as execv:
            with self.assertRaises(SystemExit):
                config.bootstrap_cli_dependencies()
        execv.assert_called_once()
        self.assertFalse((base / ".cli-venv.lock").exists())

    def test_unwritable_lock_falls_back_to_a_read_only_flock(self):
        import os
        import sandbox.core._config as config
        if os.geteuid() == 0:
            self.skipTest("root can write any lock file")
        base = self.venv(ready=False)
        self.enter(self.patched(base))
        lock = base / ".cli-venv.lock"
        lock.write_text("")
        lock.chmod(0o444)  # what a root-owned 0644 file looks like to this user
        self.addCleanup(lock.chmod, 0o644)
        entered = []
        with config._cli_venv_lock(base / ".cli-venv" / "bin" / "python"):
            entered.append(True)
        self.assertEqual(entered, [True])

    def test_unopenable_lock_proceeds_only_when_the_venv_is_converged(self):
        import os
        import sandbox.core._config as config
        if os.geteuid() == 0:
            self.skipTest("root can open any lock file")
        for ready in (True, False):
            with self.subTest(ready=ready):
                base = self.venv(ready=ready)
                patches = self.patched(base)
                for item in patches:
                    item.start()
                try:
                    lock = base / ".cli-venv.lock"
                    lock.write_text("")
                    lock.chmod(0o000)
                    cli_py = base / ".cli-venv" / "bin" / "python"
                    if ready:
                        with config._cli_venv_lock(cli_py):
                            pass
                    else:
                        with redirect_stderr(StringIO()) as err, self.assertRaises(SystemExit):
                            with config._cli_venv_lock(cli_py):
                                self.fail("an unconverged venv must not bootstrap unlocked")
                        self.assertIn("root-owned", err.getvalue())
                finally:
                    (base / ".cli-venv.lock").chmod(0o644)
                    for item in patches:
                        item.stop()


if __name__ == "__main__":
    unittest.main()
