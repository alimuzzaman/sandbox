"""Remote home lookup retries transient ssh failures; an accepted --wait keeps its job_id."""

import json
import subprocess
import unittest
from types import SimpleNamespace
from unittest import mock

from sandbox import cli
from sandbox.application.job_wait import PENDING_EXIT_CODE, wait_exit_code, wait_for_receipt
from sandbox.commands import jobs_runtime
from sandbox.core import _remote as sr
from sandbox.transports.remote_jobs import RemoteJobTransport, TailnetSshCheckRequired
from tests.test_joined_ssh_denied import CHECK_PROMPT, JOINED, POLICY_REFUSAL

HOME_COMMAND = "echo ${SANDBOX_HOME:-$HOME/sandbox}"
REMOTE = {"ssh": "ubuntu@203.0.113.7", "provisioned": True}
HOME = SimpleNamespace(returncode=0, stdout="/home/ubuntu/sandbox\n", stderr="")
CONNECT_TIMEOUT = SimpleNamespace(
    returncode=255, stdout="", stderr="ssh: connect to host 203.0.113.7 port 22: Operation timed out\n")
RESET = SimpleNamespace(returncode=255, stdout="",
                        stderr="kex_exchange_identification: read: Connection reset by peer\n")
JOB = "c" * 32


class FakeSsh:
    """Answers the home lookup from a script and job-status from ``states``."""

    def __init__(self, home_answers, states=()):
        self.home_answers = list(home_answers)
        self.states = list(states)
        self.calls = []

    @staticmethod
    def _answer(script):
        item = script.pop(0) if len(script) > 1 else script[0]
        if isinstance(item, BaseException):
            raise item
        return item

    def __call__(self, remote, command, timeout=30, **_):
        self.calls.append((command, timeout))
        if command == HOME_COMMAND:
            return self._answer(self.home_answers)
        if " job-status " in f" {command} ":
            state = self._answer(self.states)
            return SimpleNamespace(returncode=0, stdout=json.dumps(state) + "\n", stderr="")
        raise AssertionError(f"unexpected ssh command: {command}")

    def home_calls(self):
        return [call for call in self.calls if call[0] == HOME_COMMAND]


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class HomeResolutionRetryTests(unittest.TestCase):
    def resolve(self, ssh, remote=REMOTE, timeout=15):
        pauses = []
        with mock.patch.object(sr, "ssh_run", ssh):
            try:
                return sr._resolve_sandbox_home_over_ssh(
                    remote, timeout=timeout, sleep=pauses.append), pauses
            finally:
                self.pauses = pauses

    def test_connect_timeout_is_retried_and_succeeds_on_the_second_attempt(self):
        ssh = FakeSsh([CONNECT_TIMEOUT, HOME])
        home, pauses = self.resolve(ssh)
        self.assertEqual(home, "/home/ubuntu/sandbox")
        self.assertEqual(len(ssh.home_calls()), 2)
        self.assertEqual(pauses, [0.5])

    def test_exhausted_connect_failures_raise_the_typed_timeout_not_runtime_error(self):
        ssh = FakeSsh([CONNECT_TIMEOUT, RESET, CONNECT_TIMEOUT])
        with self.assertRaises(sr.RemoteHomeResolutionTimeout) as raised:
            self.resolve(ssh)
        self.assertEqual(len(ssh.home_calls()), 3)
        self.assertEqual(self.pauses, [0.5, 1.5])
        error = raised.exception
        self.assertEqual(error.error_code, "remote_home_resolution_timeout")
        self.assertEqual(error.attempts, 3)
        # A fixed label, never ssh's stderr: the host does not leak.
        self.assertNotIn("203.0.113.7", str(error))
        self.assertIn("ssh connection timed out", str(error))
        self.assertIn("3 attempts", str(error))

        mapped = cli._transient_remote_error(
            error, SimpleNamespace(remote="xspeed-dev", cmd="job-output"))
        self.assertIsNotNone(mapped)
        self.assertEqual(mapped.code, "remote_home_resolution_timeout")
        self.assertTrue(mapped.retryable)
        self.assertNotIn("\n", str(mapped))

    def test_timeout_expired_spent_the_budget_and_is_not_repeated(self):
        ssh = FakeSsh([subprocess.TimeoutExpired("ssh", 15), HOME])
        with self.assertRaises(sr.RemoteHomeResolutionTimeout) as raised:
            self.resolve(ssh)
        self.assertEqual(ssh.home_calls(), [(HOME_COMMAND, 15)])
        self.assertEqual(self.pauses, [])
        self.assertEqual(str(raised.exception),
                         "remote Sandbox home resolution timed out after 15 seconds; "
                         "no deploy mutation was attempted")

    def test_timeout_after_a_connect_failure_ends_the_retries(self):
        ssh = FakeSsh([CONNECT_TIMEOUT, subprocess.TimeoutExpired("ssh", 15), HOME])
        with self.assertRaises(sr.RemoteHomeResolutionTimeout):
            self.resolve(ssh)
        self.assertEqual(len(ssh.home_calls()), 2)
        self.assertEqual(self.pauses, [0.5])

    def test_tailnet_policy_refusal_is_not_retried(self):
        ssh = FakeSsh([POLICY_REFUSAL])
        # The probe (`true`) is refused the same way, which proves the refusal.
        def run(remote, command, timeout=30, **_):
            if command == "true":
                ssh.calls.append((command, timeout))
                return POLICY_REFUSAL
            return ssh(remote, command, timeout)
        with mock.patch.object(sr, "ssh_run", run), self.assertRaises(Exception) as raised:
            sr._resolve_sandbox_home_over_ssh(dict(JOINED), timeout=15, sleep=self.fail)
        self.assertEqual(type(raised.exception).__name__, "TailnetSshDenied")
        self.assertEqual(len(ssh.home_calls()), 1)

    def test_tailnet_check_prompt_is_not_retried(self):
        prompt = SimpleNamespace(returncode=255, stdout="", stderr=CHECK_PROMPT.decode())
        ssh = FakeSsh([prompt])
        with mock.patch.object(sr, "ssh_run", ssh), \
                self.assertRaises(TailnetSshCheckRequired):
            sr._resolve_sandbox_home_over_ssh(dict(JOINED), timeout=15, sleep=self.fail)
        self.assertEqual(len(ssh.home_calls()), 1)

    def test_check_prompt_timeout_is_not_retried(self):
        expired = subprocess.TimeoutExpired("ssh", 15, stderr=CHECK_PROMPT)
        ssh = FakeSsh([expired])
        with mock.patch.object(sr, "ssh_run", ssh), \
                self.assertRaises(TailnetSshCheckRequired):
            sr._resolve_sandbox_home_over_ssh(dict(JOINED), timeout=15, sleep=self.fail)
        self.assertEqual(len(ssh.home_calls()), 1)

    def test_remote_command_failures_are_not_retried(self):
        for answer in (SimpleNamespace(returncode=1, stdout="", stderr="sh: echo: failed\n"),
                       SimpleNamespace(returncode=127, stdout="", stderr="sh: not found\n"),
                       SimpleNamespace(returncode=0, stdout="", stderr=""),
                       # 255 without a known transport message is the command's own exit.
                       SimpleNamespace(returncode=255, stdout="", stderr="custom failure\n")):
            with self.subTest(returncode=answer.returncode, stderr=answer.stderr):
                ssh = FakeSsh([answer, HOME])
                with mock.patch.object(sr, "ssh_run", ssh), \
                        self.assertRaisesRegex(RuntimeError, "could not resolve"):
                    sr._resolve_sandbox_home_over_ssh(REMOTE, timeout=15, sleep=self.fail)
                self.assertEqual(len(ssh.home_calls()), 1)

    def test_public_resolver_retries_through_the_default_sleep(self):
        ssh = FakeSsh([RESET, HOME])
        with mock.patch.object(sr, "ssh_run", ssh), \
                mock.patch.object(sr.time, "sleep") as pause:
            self.assertEqual(sr.resolve_sandbox_home(REMOTE), "/home/ubuntu/sandbox")
        pause.assert_called_once_with(0.5)


class AcceptedWaitResilienceTests(unittest.TestCase):
    """job-start --wait after acceptance: home lookup blips never lose the job_id."""

    def wait(self, ssh, budget=60):
        transport = RemoteJobTransport(deploy=None, ssh_run=ssh,
                                       remote_lookup=lambda name: dict(REMOTE),
                                       remote_sb_path=sr.remote_sb_path)
        clock = FakeClock()
        read_state = jobs_runtime._remote_status_reader(transport, "xspeed-dev")
        observer = jobs_runtime._job_observer(read_state, transport, remote="xspeed-dev",
                                              interval=2.0)
        observer.clock, observer.sleep = clock, clock.sleep
        accepted = {"ok": True, "job_id": JOB, "request_id": "req-1"}
        with mock.patch.object(sr, "ssh_run", ssh), mock.patch.object(sr.time, "sleep"):
            accepted["result"] = wait_for_receipt(accepted, observer, budget_seconds=budget,
                                                  request_id="req-1", announce=False)
        return accepted, clock

    def test_wait_survives_a_home_lookup_timeout_and_returns_the_finished_job(self):
        # Three failed lookups exhaust one resolution; the next poll recovers.
        ssh = FakeSsh([CONNECT_TIMEOUT, CONNECT_TIMEOUT, CONNECT_TIMEOUT, HOME],
                      states=[{"ok": True, "job_id": JOB, "lifecycle": "succeeded",
                               "exit_code": 0}])
        accepted, _ = self.wait(ssh)
        self.assertTrue(accepted["ok"])
        self.assertEqual(accepted["status"], "succeeded")
        self.assertEqual(accepted["job_id"], JOB)
        self.assertEqual(wait_exit_code(accepted), 0)

    def test_wait_survives_a_non_transient_home_failure_during_polling(self):
        ssh = FakeSsh([SimpleNamespace(returncode=1, stdout="", stderr="boom\n"), HOME],
                      states=[{"ok": True, "job_id": JOB, "lifecycle": "running"},
                              {"ok": True, "job_id": JOB, "lifecycle": "failed",
                               "exit_code": 4}])
        accepted, _ = self.wait(ssh)
        self.assertEqual(accepted["job_id"], JOB)
        self.assertEqual(accepted["status"], "failed")

    def test_persistent_home_failure_ends_resumable_with_the_job_id(self):
        ssh = FakeSsh([CONNECT_TIMEOUT])
        accepted, clock = self.wait(ssh, budget=30)
        self.assertEqual(accepted["job_id"], JOB)
        self.assertEqual(accepted["request_id"], "req-1")
        self.assertEqual(accepted["acceptance"], "accepted")
        self.assertEqual(accepted["status"], "observation_unavailable")
        self.assertEqual(wait_exit_code(accepted), PENDING_EXIT_CODE)
        self.assertEqual(accepted["resume_cmd"],
                         f"sb job-status {JOB} --remote xspeed-dev --wait --follow-children")
        self.assertLessEqual(clock.now, 30)

    def test_budget_expiry_while_running_is_pending_with_the_job_id(self):
        ssh = FakeSsh([CONNECT_TIMEOUT, HOME, HOME, CONNECT_TIMEOUT, HOME],
                      states=[{"ok": True, "job_id": JOB, "lifecycle": "running"}])
        accepted, _ = self.wait(ssh, budget=10)
        self.assertEqual(accepted["job_id"], JOB)
        self.assertEqual(accepted["status"], "pending")
        self.assertEqual(wait_exit_code(accepted), PENDING_EXIT_CODE)


if __name__ == "__main__":
    unittest.main()
