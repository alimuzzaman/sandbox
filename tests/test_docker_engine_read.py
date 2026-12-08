"""Tests for read-only AF_UNIX Docker Engine socket inspection."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler
import json
import os
from pathlib import Path
import socket
import socketserver
import struct
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from sandbox.hosting import docker_engine_read as engine
from sandbox.hosting import owner_panel_gate as gate
from sandbox.hosting import server_target_selection as selection


def _start_unix_server(test_case: unittest.TestCase, routes: list | dict):
    """Run a temporary AF_UNIX HTTP/1.1 Docker mock server and return ``(sock_path, stats)``."""
    tmpdir = tempfile.TemporaryDirectory(dir="/tmp")
    test_case.addCleanup(tmpdir.cleanup)
    sock_path = str(Path(tmpdir.name).resolve() / "d.sock")
    stats = {"connections": 0, "requests": 0, "paths": []}

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_GET(self):
            stats["requests"] += 1
            stats["paths"].append(self.path)
            if callable(routes):
                status, payload = routes(self.path, stats["requests"])
            else:
                status, payload = routes.get(self.path, (404, {"message": "not found"}))
            body = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    class UnixServer(socketserver.ThreadingUnixStreamServer):
        def get_request(self):
            stats["connections"] += 1
            return super().get_request()

    server = UnixServer(sock_path, Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    test_case.addCleanup(lambda: (server.shutdown(), server.server_close()))
    return sock_path, stats


class DockerEngineReadTests(unittest.TestCase):
    def test_list_and_inspect_use_keep_alive_and_strip_secrets(self):
        id_a, id_b = "a" * 64, "b" * 64
        labels_a = {
            "com.docker.compose.project": "sandbox-host-demo-prod",
            "com.docker.compose.service": "wordpress",
            "com.docker.compose.container-number": "1",
            "com.docker.compose.oneoff": "False",
            "com.example.unrelated-secret": "drop-me",
        }
        routes = {
            '/containers/json?filters=%7B%22status%22%3A%5B%22running%22%5D%2C%22label%22%3A%5B%22com.docker.compose.project%3Dsandbox-host-demo-prod%22%2C%22com.docker.compose.oneoff%3DFalse%22%5D%7D': (
                200, [{"Id": id_a}, {"Id": id_b}],
            ),
            f"/containers/{id_a}/json": (200, {
                "Id": id_a,
                "State": {"Running": True},
                "Config": {"Cmd": ["apache2-foreground"], "Env": ["DB_PASS=secret"], "Labels": labels_a},
                "Mounts": [{"Source": "/host/secret"}],
            }),
            f"/containers/{id_b}/json": (200, {
                "Id": id_b,
                "State": {"Running": True},
                "Config": {"Cmd": ["mysqld"], "Labels": {"com.docker.compose.project": "sandbox-host-demo-prod"}},
            }),
        }
        sock_path, stats = _start_unix_server(self, routes)

        ids = engine.list_project_containers(sock_path, os.geteuid(), "sandbox-host-demo-prod", oneoff="False")
        self.assertEqual(ids, [id_a, id_b])
        records = engine.inspect_containers(sock_path, os.geteuid(), ids)
        self.assertEqual(stats["connections"], 2)  # 1 for list, 1 reused across both inspects
        self.assertEqual(stats["requests"], 3)
        self.assertEqual(records[0]["id"], id_a)
        self.assertTrue(records[0]["running"])
        self.assertEqual(records[0]["cmd"], ["apache2-foreground"])
        self.assertEqual(set(records[0]["labels"]), set(engine.ALLOWED_COMPOSE_LABELS))
        self.assertNotIn("Env", records[0])
        self.assertNotIn("Mounts", records[0])
        self.assertNotIn("com.example.unrelated-secret", records[0]["labels"])

    def test_404_oversize_and_http_errors_raise_typed_socket_errors(self):
        id_a = "a" * 64
        routes = {
            f"/containers/{id_a}/json": (404, {"message": "no such container"}),
            f"/containers/{'b' * 64}/json": (500, {"message": "boom"}),
            f"/containers/{'c' * 64}/json": (200, b"{" + b"x" * (1 << 20) + b"}"),
        }
        sock_path, _ = _start_unix_server(self, routes)

        with self.assertRaises(engine.ContainerNotFoundError) as missing:
            engine.inspect_containers(sock_path, os.geteuid(), [id_a])
        self.assertEqual(missing.exception.container_id, id_a)

        with self.assertRaises(engine.DockerSocketError):
            engine.inspect_containers(sock_path, os.geteuid(), ["b" * 64])

        with self.assertRaises(engine.DockerSocketError):
            engine.inspect_containers(sock_path, os.geteuid(), ["c" * 64])

    def test_peer_cred_verification_accepts_owner_or_root_and_refuses_foreign_uid(self):
        class FakeSock:
            def __init__(self, pid, uid):
                self.cred = struct.pack("3i", pid, uid, 0)

            def getsockopt(self, level, optname, buflen):
                return self.cred

        with patch.object(socket, "SO_PEERCRED", 17, create=True):
            engine._verify_peer_cred(FakeSock(100, 1000), 1000)
            engine._verify_peer_cred(FakeSock(1, 0), 1000)
            for pid, uid in ((0, 1000), (100, 1001)):
                with self.assertRaises(engine.DockerSocketError):
                    engine._verify_peer_cred(FakeSock(pid, uid), 1000)

    def test_resolve_owner_socket_respects_platform_remote_only_and_env(self):
        from sandbox.application.server_cli import ServerCliOwner
        sock_path, _ = _start_unix_server(self, {})
        owner = ServerCliOwner(1000, "/home/u", "/home/u/sandbox", "/sb", "m", "k", "r")
        with patch.object(engine.sys, "platform", "linux"), \
                patch("sandbox.core._docker.local_runtime_selection",
                      return_value=SimpleNamespace(remote_only=False)):
            self.assertIsNone(engine.resolve_owner_socket(owner, {}))
            self.assertIsNone(engine.resolve_owner_socket(SimpleNamespace(uid=1000), {"DOCKER_HOST": "unix://" + sock_path}))
            self.assertIsNone(engine.resolve_owner_socket(owner, {"DOCKER_HOST": "tcp://127.0.0.1:2375"}))
            self.assertEqual(engine.resolve_owner_socket(owner, {"DOCKER_HOST": "unix://" + sock_path}), sock_path)
        with patch.object(engine.sys, "platform", "linux"), \
                patch("sandbox.core._docker.local_runtime_selection",
                      return_value=SimpleNamespace(remote_only=True)):
            self.assertIsNone(engine.resolve_owner_socket(owner, {"DOCKER_HOST": "unix://" + sock_path}))
        with patch.object(engine.sys, "platform", "darwin"):
            self.assertIsNone(engine.resolve_owner_socket(owner, {"DOCKER_HOST": "unix://" + sock_path}))

    def test_gate_and_target_selection_use_socket_without_cli_and_retry_on_churn(self):
        proj = "sandbox-host-demo-prod"
        wp_id, db_id = "1" * 64, "2" * 64
        tmp_id = "3" * 64
        scan = {"list_calls": 0}

        def routes(path, _req_num):
            if path.startswith("/containers/json"):
                scan["list_calls"] += 1
                # First list sees transient container that disappears before inspect (404), triggering retry.
                if scan["list_calls"] == 1:
                    return 200, [{"Id": wp_id}, {"Id": db_id}, {"Id": tmp_id}]
                return 200, [{"Id": wp_id}, {"Id": db_id}]
            if path in (f"/containers/{wp_id}/json", f"/containers/{wp_id[:12]}/json"):
                return 200, {
                    "Id": wp_id, "State": {"Running": True},
                    "Config": {"Cmd": ["apache2-foreground"], "Labels": {
                        "com.docker.compose.project": proj,
                        "com.docker.compose.project.config_files": "/src/compose.yml,/rt/override.yml",
                        "com.docker.compose.project.working_dir": "/src",
                        "com.docker.compose.service": "wordpress",
                        "com.docker.compose.container-number": "1",
                        "com.docker.compose.oneoff": "False",
                    }},
                }
            if path in (f"/containers/{db_id}/json", f"/containers/{db_id[:12]}/json"):
                return 200, {
                    "Id": db_id, "State": {"Running": True},
                    "Config": {"Cmd": ["mysqld"], "Labels": {
                        "com.docker.compose.project": proj,
                        "com.docker.compose.project.config_files": "/src/compose.yml,/rt/override.yml",
                        "com.docker.compose.project.working_dir": "/src",
                        "com.docker.compose.service": "db",
                        "com.docker.compose.container-number": "1",
                        "com.docker.compose.oneoff": "False",
                    }},
                }
            return 404, {"message": "no such container"}

        sock_path, _ = _start_unix_server(self, routes)
        owner = SimpleNamespace(uid=os.geteuid(), home="/tmp")
        snapshot = {
            "project": "demo", "environment": "prod",
            "services": [
                {"name": "wordpress", "index": 1, "container_id": wp_id[:12]},
                {"name": "db", "index": 1, "container_id": db_id[:12]},
            ],
        }
        with patch.object(engine, "resolve_owner_socket", return_value=sock_path), \
                patch.object(gate, "_environment", return_value={"DOCKER_HOST": "unix://" + sock_path}), \
                patch.object(gate.subprocess, "run", side_effect=AssertionError("docker CLI should not run")):
            ids, lines = selection._compose_containers_socket(sock_path, owner.uid, proj, check=lambda: None)
            self.assertEqual(ids, [wp_id, db_id])
            self.assertEqual(len(lines), 2)
            observed = gate._observe_bound(owner, snapshot)
            self.assertEqual(observed[0][0], "wordpress")
            self.assertEqual(observed[0][2], wp_id)
            running = gate._running_services(owner, proj)
            self.assertEqual(running, {wp_id, db_id})


if __name__ == "__main__":
    unittest.main()
