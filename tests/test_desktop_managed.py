"""Exercise the desktop contract over the CLI's actual loopback listener."""
import contextlib
import http.client
import io
import json
import os
from pathlib import Path
import secrets
import select
import signal
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from tests.subprocess_support import run_test_process, synthetic_environment


class ManagedWebTests(unittest.TestCase):
    def setUp(self):
        home = self.enterContext(tempfile.TemporaryDirectory())
        self.settings = {"HOME": home, "SANDBOX_HOME": home, "SANDBOX_RUNTIME": home + "/runtime"}
        self.command = [str(Path(__file__).resolve().parents[1] / "sb"), "web", "--desktop-managed"]

    def test_private_listener_lifetime_and_request_gate(self):
        key = secrets.token_hex(32)
        with subprocess.Popen(self.command, env=synthetic_environment(self.settings),
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
            try:
                child.stdin.write((key + "\n").encode())
                child.stdin.flush()
                self.assertTrue(select.select([child.stdout], [], [], 15)[0])
                endpoint = json.loads(child.stdout.readline(512))
                port = endpoint["port"]
                self.assertEqual(endpoint, {"protocol": 1, "host": "127.0.0.1", "port": port})
                self.assertGreater(port, 0)
                for method, path, keys, status in (
                    ("GET", "/", [], 403), ("GET", "/api/runs", ["invalid"], 403),
                    ("GET", "/api/instances", [key, key], 403),
                    ("DELETE", "/api/instance/demo/snapshot/a", [], 403),
                    ("POST", "/api/action", [], 403),
                    ("GET", "/runs", [key], 200), ("GET", "/api/runs", [key], 200),
                    ("GET", "/api/instances", [key], 200),
                    ("GET", "/api/usage", [key], 200),
                ):
                    with self.subTest(method=method, path=path), contextlib.closing(
                            http.client.HTTPConnection("127.0.0.1", port, timeout=10)) as connection:
                        connection.putrequest(method, path)
                        for value in keys:
                            connection.putheader("X-Sandbox-Desktop-Key", value)
                        connection.endheaders()
                        reply = connection.getresponse()
                        self.assertEqual(reply.status, status)
                        data = reply.read()
                        self.assertFalse(key.encode() in data)
                        if path == "/api/usage":
                            counts = json.loads(data)["feedback"]
                            self.assertEqual(set(counts), {"unreviewed", "open", "in_progress",
                                                           "blocked", "resolved", "verified"})
                            self.assertTrue(all(type(value) is int for value in counts.values()))
                child.stdin.close()
                self.assertEqual(child.wait(timeout=5), 0)
                self.assertEqual(child.stdout.read(), b"")
            finally:
                if child.poll() is None:
                    child.kill()

    def test_signal_shutdown_releases_managed_state_only_after_exit(self):
        for sig in (signal.SIGINT, signal.SIGHUP, signal.SIGTERM):
            with self.subTest(signal=sig), subprocess.Popen(
                    self.command, env=synthetic_environment(self.settings),
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    start_new_session=True) as child:
                try:
                    child.stdin.write((secrets.token_hex(32) + "\n").encode())
                    child.stdin.flush()
                    self.assertTrue(select.select([child.stdout], [], [], 15)[0])
                    self.assertGreater(json.loads(child.stdout.readline(512))["port"], 0)
                    second = run_test_process(
                        self.command, env=self.settings, timeout=15, capture_output=True,
                        input=(secrets.token_hex(32) + "\n").encode())
                    self.assertEqual(second.returncode, 1)
                    self.assertEqual(json.loads(second.stdout), {"protocol": 1, "error": "state_busy"})
                    child.send_signal(sig)
                    self.assertEqual(child.wait(timeout=5), 0)
                finally:
                    if child.poll() is None:
                        child.kill()

    def test_bad_handshake_or_conflicting_listener_options_refused(self):
        for extra in ([], ["--host", "0.0.0.0"], ["--port", "8811"], ["--open"], ["--exact-port"]):
            with self.subTest(extra=extra):
                line = secrets.token_hex(32) if extra else "bad"
                result = run_test_process([*self.command, *extra], env=self.settings, timeout=15,
                                          input=(line + "\n").encode(), capture_output=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn(b'"protocol"', result.stdout)

    def test_desktop_start_does_not_migrate_or_rewrite_installation(self):
        from sandbox import cli
        from sandbox.commands import migrate
        handler = mock.Mock()
        with mock.patch("sys.argv", ["sb", "web", "--desktop-managed"]), \
                mock.patch.object(cli, "COMMANDS", {"web": handler}), \
                mock.patch.object(cli, "load_config", return_value={}), \
                mock.patch.object(cli, "resolve_instances", return_value={}), \
                mock.patch.object(cli, "write_compose_files") as compose, \
                mock.patch.object(cli, "write_env_for_compose") as write_env, \
                mock.patch.object(migrate, "maybe_auto_migrate") as relocate, \
                mock.patch.object(migrate, "finalize_auto_migration") as finalize:
            cli.main()
        handler.assert_called_once()
        for effect in (compose, write_env, relocate, finalize):
            effect.assert_not_called()

    def test_eof_closes_listener_then_drains_accepted_work(self):
        from sandbox.commands import ui_dash
        listener = mock.MagicMock(server_port=8765)
        pending = {"done": False}
        def finish(_seconds):
            listener.shutdown.assert_called_once()
            listener.__exit__.assert_called_once()
            import fcntl
            with (Path(self.settings["SANDBOX_HOME"]) / ".desktop-managed.lock").open("rb") as lock:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            pending["done"] = True
        reader, writer = os.pipe()
        with os.fdopen(writer, "wb") as stream:
            stream.write((secrets.token_hex(32) + "\n").encode())
        pipe = os.fdopen(reader, "r")
        with pipe, mock.patch("sys.stdin", pipe), contextlib.redirect_stdout(io.StringIO()), \
                mock.patch("sandbox.core._paths._sandbox_base", return_value=Path(self.settings["SANDBOX_HOME"])), \
                mock.patch("http.server.ThreadingHTTPServer", return_value=listener), \
                mock.patch.object(ui_dash, "_web_jobs", {"active": pending}), \
                mock.patch.object(ui_dash.time, "sleep", side_effect=finish):
            ui_dash.cmd_web({}, SimpleNamespace(desktop_managed=True))
        self.assertTrue(pending["done"])
