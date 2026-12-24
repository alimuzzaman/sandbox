"""Job reads over the control service (docs/decisions/0020)."""
import asyncio
import os
import pwd
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from sandbox.core import _remote
from sandbox.remote_runtime import job_read
from sandbox.transports.remote_jobs import RemoteJobTransport, RemoteJobTransportError

JOB = "a" * 32
MARKER, IDENTITY = "b" * 24, "c" * 24
REMOTE = {"joined": True, "provisioned": True, "ssh": "alim@box", "control_transport": "tailscale",
          "control_access": "tailnet", "tailscale_host": "100.64.0.9",
          "control_url": "http://100.64.0.9:9174", "mcp_service": {"ownership_marker": MARKER},
          "control_identity": {"schema_version": 1, "target_identity": IDENTITY}}


def answer(stdout='{"ok": true, "lifecycle": "running"}\n', stderr="", **changes):
    return {"job_read_schema": 1, "account": "alim", "ownership_marker": MARKER,
            "target_identity": IDENTITY, "returncode": 0,
            "output": job_read.pack(stdout, stderr), **changes}


class ClientTest(unittest.TestCase):
    def setUp(self):
        job_read._retry_at.clear()
        self.addCleanup(job_read._retry_at.clear)
        self.ssh = []

    def status(self, reply, remote=REMOTE):
        def ssh_run(_remote_record, command, timeout):
            self.ssh.append(command)
            return subprocess.CompletedProcess([], 0, '{"ok": true, "lifecycle": "over-ssh"}\n', "")
        with mock.patch.object(_remote, "_remote_control_request", side_effect=reply) as request:
            result = RemoteJobTransport(
                deploy=None, ssh_run=ssh_run, remote_lookup=lambda _name: remote,
                remote_sb_path=_remote.remote_sb_path).status("box", JOB)
        self.requests = request.call_args_list
        return result["lifecycle"]

    def test_a_read_needs_no_ssh(self):
        self.assertEqual(self.status([answer()]), "running")
        self.assertEqual(self.ssh, [])
        self.assertEqual(self.requests[0].args[1], "/job-read")
        self.assertEqual(self.requests[0].kwargs["payload"], {"argv": ["job-status", JOB, "--json"]})

    def test_anything_but_the_recorded_service_is_asked_over_ssh(self):
        cases = {
            "an older server": RuntimeError("remote control returned HTTP 404"),
            "another machine": answer(target_identity="d" * 24),
            "another service": answer(ownership_marker="d" * 24),
            "another account": answer(account="bob"),
            "a newer answer": answer(job_read_schema=2),
            "no exit code": answer(returncode=None),
            "no output": answer(output=None),
            "damaged output": answer(output="AAAA"),
            "half an output": answer(output=answer()["output"][:24]),
            "output of another shape": answer(stdout=1),
            "an error object": {"ok": False},
        }
        for label, reply in cases.items():
            with self.subTest(label):
                job_read._retry_at.clear()
                self.ssh.clear()
                self.assertEqual(self.status([reply]), "over-ssh")
                self.assertEqual(len(self.ssh), 1)

    def test_after_a_failure_the_next_reads_go_straight_to_ssh(self):
        self.assertEqual(self.status([RuntimeError("unreachable")]), "over-ssh")
        self.assertEqual(self.status([answer()]), "over-ssh")
        self.assertEqual(self.requests, [])
        with mock.patch.object(job_read.time, "monotonic",
                               return_value=time.monotonic() + job_read.RETRY_SECONDS + 1):
            self.assertEqual(self.status([answer()]), "running")

    def test_a_registration_without_pins_or_a_join_is_not_asked(self):
        for changes in ({"joined": False}, {"mcp_service": {}}, {"control_identity": None},
                        {"ssh": "box"}):
            with self.subTest(changes):
                self.assertEqual(self.status([answer()], {**REMOTE, **changes}), "over-ssh")
                self.assertEqual(self.requests, [])

    def test_a_failed_command_fails_as_over_ssh(self):
        reply = answer(returncode=1, stdout='{"ok": false, "code": "job_not_found", "error": "no"}\n')
        with mock.patch.object(_remote, "_remote_control_request", return_value=reply), \
                self.assertRaises(RemoteJobTransportError) as caught:
            RemoteJobTransport(deploy=None, ssh_run=None, remote_lookup=lambda _name: REMOTE,
                               remote_sb_path=_remote.remote_sb_path).control("box", ["job-status", JOB])
        self.assertEqual(caught.exception.remote_code, "job_not_found")

    def test_commands_that_change_something_are_never_sent(self):
        request = mock.Mock()
        for command in ("job-cancel", "job-start", "job-capabilities"):
            self.assertIsNone(job_read.read(REMOTE, [command, JOB, "--json"], timeout=25, request=request))
        request.assert_not_called()

    def test_the_wait_of_an_output_read_extends_its_timeout(self):
        request = mock.Mock(return_value=answer())
        for wait, expected in ((0, 10), (8, 18), (20, 25)):
            job_read.read(REMOTE, ["job-output", JOB, "--wait-seconds", str(wait), "--json"],
                          timeout=25, request=request)
            self.assertEqual(request.call_args.kwargs["timeout"], expected)


class ServerTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.login = Path(directory.name).resolve()
        self.home = self.login / "sandbox"
        (self.home / "sb-src").mkdir(parents=True)
        account = SimpleNamespace(pw_dir=str(self.login), pw_name="alim")
        for patcher in (mock.patch.object(pwd, "getpwuid", return_value=account),
                        mock.patch.dict(os.environ, {"SANDBOX_REMOTE_MCP_TOKEN": "secret-sentinel"})):
            patcher.start()
            self.addCleanup(patcher.stop)

    def sb(self, script):
        path = self.home / "sb-src" / "sb"
        path.write_text("#!/bin/sh\n" + script)
        path.chmod(0o700)

    def serve(self, *argv, home=None):
        return asyncio.run(job_read.serve({"argv": list(argv)}, home=home or self.home,
                                          marker=MARKER, target_identity=IDENTITY))

    def test_it_returns_what_sb_printed_and_who_answered(self):
        self.sb('echo "$@"; echo note >&2; exit 3\n')
        self.assertEqual(self.serve("job-status", JOB, "--json"), answer(
            returncode=3, stdout=f"job-status {JOB} --json\n", stderr="note\n"))

    def test_the_control_token_does_not_reach_the_command(self):
        self.sb("env; pwd\n")
        out = job_read.unpack(self.serve("job-list", "--json")["output"])[0]
        self.assertNotIn("secret-sentinel", out)
        self.assertIn(f"HOME={self.login}", out)

    def test_only_plain_job_reads_run(self):
        self.sb(f"touch {self.home}/ran\n")
        refused = [
            ["job-cancel", JOB, "--json"], ["host", "down", "--json"], ["job-status", JOB],
            ["job-status", JOB, "--remote", "other", "--json"],
            ["job-status", JOB, "--remote=other", "--json"],
            ["job-status", JOB, "--rem", "other", "--json"],
            ["job-status", JOB, "--wait", "--json"],
            ["job-artifact-get", JOB, "x", "--output-file", "/tmp/x", "--json"],
            ["job-list", "--project-dir", "/", "--json"], ["job-status", "", "--json"],
            ["job-status", "a\0b", "--json"], ["--json", "job-status"],
        ]
        for argv in refused:
            with self.subTest(argv), self.assertRaises(job_read.ReadRefused) as caught:
                self.serve(*argv)
            self.assertEqual(caught.exception.status, 400)
        for body in (None, [], {}, {"argv": "job-status"}, {"argv": ["job-status", 1, "--json"]}):
            with self.subTest(body), self.assertRaises(job_read.ReadRefused):
                job_read.checked_argv(body)
        self.assertFalse((self.home / "ran").exists())

    def test_every_option_the_transport_sends_is_accepted(self):
        sent = []
        transport = RemoteJobTransport(deploy=None, ssh_run=None, remote_lookup=lambda _name: REMOTE,
                                       remote_sb_path=_remote.remote_sb_path)

        def request(_remote_record, _path, *, timeout, payload):
            sent.append(job_read.checked_argv(payload))
            return answer(stdout='{"ok": true, "jobs": [], "artifacts": []}\n')
        with mock.patch.object(_remote, "_remote_control_request", side_effect=request):
            transport.status("box", JOB)
            transport.list("box", project_identity="d" * 64, workspace="w", active_only=True,
                           lifecycle="running", kind="exec", cursor_job_id=JOB)
            transport.read_output("box", JOB, cursor="c", offset=1, tail_bytes=1, lines=1, since="1h",
                                  wait_seconds=1, profile="smart")
            transport.metrics("box", JOB)
            transport.artifacts("box", JOB)
            transport.artifact_get("box", JOB, "x")
        self.assertEqual(len(sent), 6)

    def test_another_home_than_an_ssh_login_uses_is_refused(self):
        with self.assertRaises(job_read.ReadRefused) as caught:
            self.serve("job-list", "--json", home=self.login / "elsewhere")
        self.assertEqual(caught.exception.status, 404)

    def test_a_busy_service_refuses(self):
        with mock.patch.object(job_read, "_running", job_read.MAX_RUNNING), \
                self.assertRaises(job_read.ReadRefused) as caught:
            self.serve("job-list", "--json")
        self.assertEqual(caught.exception.status, 503)

    def test_a_read_that_hangs_is_ended_with_its_children(self):
        self.sb(f"sleep 30 & echo $! > {self.home}/child; wait\n")
        with mock.patch.object(job_read, "RUN_SECONDS", 1), \
                self.assertRaises(job_read.ReadRefused) as caught:
            self.serve("job-list", "--json")
        self.assertEqual(caught.exception.status, 504)
        self.assertEqual(job_read._running, 0)
        child = int((self.home / "child").read_text())
        for _ in range(50):
            state = subprocess.run(["/bin/ps", "-o", "stat=", "-p", str(child)],
                                   capture_output=True, text=True).stdout.strip()
            if not state or state.startswith("Z"):
                return
            time.sleep(0.02)
        self.fail("the child still runs")


class StartupTest(unittest.TestCase):
    def test_a_job_read_does_not_load_the_config_and_runtime_modules(self):
        code = ("import sys; sys.argv = ['sb', 'job-list']; import sandbox.commands.jobs_runtime; "
                "print([m for m in ('sandbox.config.facade', 'sandbox.runtimes.compose') if m in sys.modules])")
        run = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True,
                             cwd=Path(__file__).resolve().parent.parent)
        self.assertEqual(run.stdout.strip(), "[]")


if __name__ == "__main__":
    unittest.main()
