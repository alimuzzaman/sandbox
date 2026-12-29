"""Job reads over the control service (docs/decisions/0020)."""
import asyncio
import contextlib
import io
import itertools
import json
import os
import pwd
import socket
import subprocess
import sys
import tempfile
import threading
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
        for wait, expected in ((0, 3), (8, 11), (20, 23)):
            job_read.read(REMOTE, ["job-output", JOB, "--wait-seconds", str(wait), "--json"],
                          timeout=25, request=request)
            self.assertEqual(request.call_args.kwargs["timeout"], expected)


class BadReplyTest(unittest.TestCase):
    """The real HTTP client against a real socket that answers wrongly."""

    HEAD = b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
    REPLIES = {
        "not HTTP": b"SSH-2.0-OpenSSH_9.9\r\n",
        "a broken chunk": HEAD + b"Transfer-Encoding: chunked\r\n\r\nzz\r\n{}\r\n",
        "a short body": HEAD + b"Content-Length: 500\r\n\r\n{",
        "an endless header": b"HTTP/1.1 200 OK\r\nX: " + b"a" * 70000 + b"\r\n\r\n",
        "nothing": b"",
    }

    def setUp(self):
        job_read._retry_at.clear()
        self.addCleanup(job_read._retry_at.clear)
        self.ssh, self.requests, self.hold = [], [], threading.Event()

    def listen(self, reply, *, drip=False):
        """Send every control connection to a socket that sends ``reply`` (None: stays silent).

        ``drip``: the last part never ends; a byte arrives well inside every socket timeout.
        """
        listener = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(listener.close)
        self.addCleanup(self.hold.set)
        connect = socket.create_connection

        def answer_one():
            connection, _peer = listener.accept()
            with connection:
                received = b""
                while b'"argv"' not in received or not received.endswith(b"}"):
                    received += connection.recv(65536)
                self.requests.append(received)
                if reply is None:
                    self.hold.wait(10)
                else:
                    connection.sendall(reply)
                    with contextlib.suppress(OSError):
                        while drip and not self.hold.wait(0.02):
                            connection.sendall(b" ")
        threading.Thread(target=answer_one, daemon=True).start()
        patcher = mock.patch("socket.create_connection", side_effect=lambda _address, *args, **kwargs:
                             connect(listener.getsockname(), *args, **kwargs))
        patcher.start()
        self.addCleanup(patcher.stop)

    def ssh_run(self, _remote_record, command, timeout):
        self.ssh.append(command)
        return subprocess.CompletedProcess([], 0, json.dumps(
            {"ok": True, "job_id": JOB, "lifecycle": "succeeded", "exit_code": 0}) + "\n", "")

    def transport(self):
        return RemoteJobTransport(deploy=None, ssh_run=self.ssh_run, remote_lookup=lambda _name: REMOTE,
                                  remote_sb_path=_remote.remote_sb_path)

    def test_a_bad_reply_is_asked_over_ssh(self):
        for label, reply in self.REPLIES.items():
            with self.subTest(label):
                self.setUp()
                self.listen(reply)
                self.assertEqual(self.transport().status("box", JOB)["lifecycle"], "succeeded")
                self.assertEqual((len(self.requests), len(self.ssh)), (1, 1))
                mock.patch.stopall()

    def test_a_silent_service_costs_the_short_limit(self):
        self.listen(None)
        with mock.patch.object(job_read, "REPLY_SECONDS", 0.3):
            started = time.monotonic()
            self.assertEqual(self.transport().status("box", JOB)["lifecycle"], "succeeded")
        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual((len(self.requests), len(self.ssh)), (1, 1))

    def test_joined_http_status_and_lookup_share_absolute_deadlines(self):
        """An answer that keeps coming, in its body or its headers, ends with the budget."""
        from sandbox.transports import lost_job_answer
        submission = SimpleNamespace(remote_name="box", project_identity="project:" + "c" * 64,
                                     request_id="once")
        reads = {
            "status": lambda: self.assertEqual(
                self.transport().status("box", JOB, budget_seconds=0.4)["code"], "remote_ssh_timeout"),
            "lookup": lambda: self.assertRaises(
                RemoteJobTransportError, lost_job_answer._look_up, self.transport(), submission,
                [], {}, "/srv/w", "/srv/s", True),
        }
        parts = {"body": self.HEAD + b"Content-Length: 100000\r\n\r\n{",
                 "headers": b"HTTP/1.1 200 OK\r\nX: "}
        for (read, call), (part, reply) in itertools.product(reads.items(), parts.items()):
            with self.subTest(read=read, part=part), \
                    mock.patch.object(lost_job_answer, "LOOKUP_SECONDS", 0.4):
                self.setUp()
                self.listen(reply, drip=True)
                finished = threading.Event()

                def attempt():
                    call()
                    finished.set()
                # Without the deadline the read would go on until the drip stops.
                worker = threading.Thread(target=attempt, daemon=True)
                worker.start()
                ended = finished.wait(10)
                self.hold.set()
                worker.join(10)
                mock.patch.stopall()
                self.assertTrue(ended)
                self.assertEqual((len(self.requests), self.ssh), (1, []))

    def test_budget_expiry_closes_chunked_control_response(self):
        """Endless trailer lines are no body bytes, so no size limit ends them."""
        listener = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(listener.close)
        self.addCleanup(self.hold.set)
        closed = threading.Event()

        def peer():
            connection, _peer = listener.accept()
            with connection:
                connection.recv(65536)
                connection.sendall(self.HEAD + b"Transfer-Encoding: chunked\r\n\r\n2\r\n{}\r\n0\r\n")
                try:
                    while not self.hold.wait(0.02):
                        connection.sendall(b"X: y\r\n")
                except OSError:
                    closed.set()
        threading.Thread(target=peer, daemon=True).start()
        connect = socket.create_connection
        workers = []
        request = _remote._remote_control_request

        def watched(*args, **kwargs):
            workers.append(threading.current_thread())
            return request(*args, **kwargs)
        failed = []
        with mock.patch("socket.create_connection", side_effect=lambda _address, *args, **kwargs:
                        connect(listener.getsockname(), *args, **kwargs)), \
                mock.patch.object(threading, "excepthook", failed.append), \
                mock.patch.object(_remote, "_remote_control_request", watched):
            state = self.transport().status("box", JOB, budget_seconds=0.4)
            self.assertEqual(state["code"], "remote_ssh_timeout")
            self.assertTrue(closed.wait(10))
            self.assertEqual(len(workers), 1)
            workers[0].join(10)
        self.assertFalse(workers[0].is_alive())
        self.assertEqual((failed, self.ssh), ([], []))

    def test_a_connection_made_after_expiry_is_closed(self):
        watch = _remote._ControlWatch()
        ours, theirs = socket.socketpair()
        self.addCleanup(theirs.close)
        watch.end()
        with self.assertRaises(TimeoutError):
            watch.connect(lambda: ours)
        self.assertEqual(ours.fileno(), -1)

    def test_a_finished_budgeted_read_keeps_its_answer_and_no_socket(self):
        reply = json.dumps(answer()).encode()
        self.listen(self.HEAD + b"Content-Length: %d\r\n\r\n" % len(reply) + reply)
        ended = []
        end = _remote._ControlWatch.end

        def observe(watch):
            end(watch)
            ended.append(watch._sockets)
        with mock.patch.object(_remote._ControlWatch, "end", observe):
            self.assertEqual(
                self.transport().status("box", JOB, budget_seconds=10)["lifecycle"], "running")
        self.assertEqual((ended, self.ssh), ([[]], []))

    def test_a_read_without_a_budget_is_not_cut_short(self):
        self.listen(None)
        with mock.patch.object(_remote, "_control_request_by") as bounded, \
                mock.patch.object(job_read, "REPLY_SECONDS", 0.1):
            self.transport().status("box", JOB)
        bounded.assert_not_called()

    def test_a_start_with_a_wait_still_names_the_accepted_job(self):
        from sandbox.commands import jobs_runtime
        target = SimpleNamespace(kind="remote", target_kind="remote", project_root="/srv/project",
                                 project_identity="p", workspace_label="default", remote_name="box")
        args = SimpleNamespace(
            local=False, remote="box", project_dir=".", workspace="default", request_id="r-1",
            source_identity="sha256:" + "a" * 64, project_identity="p", kind="exec", timeout=60,
            profile="exec", output_profile=None, command=["true"], wait=True, wait_timeout=20, json=True)
        for label in ("not HTTP", "a broken chunk"):
            with self.subTest(label):
                self.setUp()
                self.listen(self.REPLIES[label])
                printed = io.StringIO()
                with mock.patch.object(jobs_runtime, "durable_job_dependencies", return_value={
                            "target_service": SimpleNamespace(resolve=lambda _request: target)}), \
                        mock.patch.object(jobs_runtime, "_refuse_non_git_source"), \
                        mock.patch.object(RemoteJobTransport, "submit",
                                          return_value={"ok": True, "job_id": JOB, "request_id": "r-1"}), \
                        mock.patch.object(_remote, "get_remote", return_value=REMOTE), \
                        mock.patch.object(_remote, "ssh_run", self.ssh_run), \
                        contextlib.redirect_stdout(printed):
                    jobs_runtime.cmd_job_start(None, args)
                receipt = json.loads(printed.getvalue())
                self.assertEqual((receipt["job_id"], receipt["status"], receipt["ok"]),
                                 (JOB, "succeeded", True))
                self.assertEqual((len(self.requests), len(self.ssh)), (1, 1))
                mock.patch.stopall()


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
            ["job-panel-runs", "2", "-", "30"], ["job-panel-runs", "1", "../ledger", "30"],
            ["job-panel-runs", "1", "-", "101"], ["job-panel-runs", "1", "-", "30", "--json"],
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
            if sent[-1][0] == "job-metrics":
                return answer(stdout=json.dumps({"ok": True, "job_id": JOB, "samples": [{"timestamp": 1}]}))
            if sent[-1][0] == "job-output":
                return answer(stdout=json.dumps({"ok": True, "job_id": JOB, "stream": "combined", "data": ""}))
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

    def test_a_run_ends_ten_seconds_after_the_wait_it_was_asked_for(self):
        limits = []

        async def run(_command, _account, limit):
            limits.append(limit)
            return 0, b"", b""
        with mock.patch.object(job_read, "_run", run):
            for wait in ([], ["--wait-seconds", "8"], ["--wait-seconds", "99999"]):
                self.serve("job-output", JOB, *wait, "--json")
            for wait in (["--wait-seconds"], ["--wait-seconds", "x"]):
                with self.assertRaises(job_read.ReadRefused) as caught:
                    self.serve("job-output", JOB, "--json", *wait)
                self.assertEqual(caught.exception.status, 400)
        self.assertEqual(limits, [10, 18, 30])

    def test_a_read_that_hangs_is_ended_with_its_children(self):
        self.sb(f"sleep 300 & echo $! > {self.home}/child; wait\n")
        recorded = self.home / "child"
        wait_for = asyncio.wait_for

        async def once_the_child_runs(answer, limit):
            # The limit counts from the moment there is a child to end.
            answer = asyncio.ensure_future(answer)
            end = time.monotonic() + 60
            while not (recorded.exists() and recorded.read_text().strip()):
                self.assertLess(time.monotonic(), end, "the child never started")
                await asyncio.sleep(0.02)
            return await wait_for(answer, limit)
        with mock.patch.object(job_read, "RUN_SECONDS", 1), \
                mock.patch.object(asyncio, "wait_for", once_the_child_runs), \
                self.assertRaises(job_read.ReadRefused) as caught:
            self.serve("job-list", "--json")
        self.assertEqual(caught.exception.status, 504)
        self.assertEqual(job_read._running, 0)
        child = int(recorded.read_text())
        end = time.monotonic() + 30
        while time.monotonic() < end:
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
