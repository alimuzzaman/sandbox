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
            '/containers/json?filters=%7B%22label%22%3A%5B%22com.docker.compose.project%3Dsandbox-host-demo-prod%22%2C%22com.docker.compose.oneoff%3DFalse%22%5D%7D': (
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
                      return_value=SimpleNamespace(remote_only=False)), \
                patch.object(engine.os, "access", return_value=True):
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

    def test_resolve_owner_socket_context_priority_and_access_checks(self):
        from sandbox.application.server_cli import ServerCliOwner
        import stat as stat_mod

        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        home = Path(tmpdir.name).resolve()
        (home / ".docker").mkdir()
        owner = ServerCliOwner(1000, str(home), str(home / "sandbox"), "/sb", "m", "k", "r")
        sock_stat = SimpleNamespace(st_mode=stat_mod.S_IFSOCK | 0o660)
        accessible = {"/var/run/docker.sock", "/run/user/1000/docker.sock"}

        with patch.object(engine.sys, "platform", "linux"), \
                patch("sandbox.core._docker.local_runtime_selection",
                      return_value=SimpleNamespace(remote_only=False)), \
                patch.object(engine.os, "stat", return_value=sock_stat), \
                patch.object(engine.os, "access", side_effect=lambda p, _m: p in accessible):
            # Default context prefers /var/run/docker.sock over $XDG_RUNTIME_DIR/docker.sock.
            self.assertEqual(engine.resolve_owner_socket(owner, {"XDG_RUNTIME_DIR": "/run/user/1000"}), "/var/run/docker.sock")

            # Rootless context selects $XDG_RUNTIME_DIR/docker.sock cleanly.
            (home / ".docker" / "config.json").write_text('{"currentContext": "rootless"}')
            self.assertEqual(engine.resolve_owner_socket(owner, {"XDG_RUNTIME_DIR": "/run/user/1000"}), "/run/user/1000/docker.sock")

            # Custom context returns None so Docker CLI handles it.
            (home / ".docker" / "config.json").write_text('{"currentContext": "colima"}')
            self.assertIsNone(engine.resolve_owner_socket(owner, {"XDG_RUNTIME_DIR": "/run/user/1000"}))

            # Unreadable /var/run/docker.sock falls back to accessible $XDG_RUNTIME_DIR/docker.sock.
            (home / ".docker" / "config.json").unlink()
            accessible.remove("/var/run/docker.sock")
            self.assertEqual(engine.resolve_owner_socket(owner, {"XDG_RUNTIME_DIR": "/run/user/1000"}), "/run/user/1000/docker.sock")

    def test_inspect_containers_rejects_mismatched_id_or_invalid_cmd_and_labels(self):
        id_a, id_b, id_c = "a" * 64, "b" * 64, "c" * 64
        routes = {
            f"/containers/{id_a[:12]}/json": (200, {
                "Id": "f" * 64, "State": {"Running": True}, "Config": {"Cmd": ["ok"], "Labels": {}},
            }),
            f"/containers/{id_b}/json": (200, {
                "Id": id_b, "State": {"Running": True}, "Config": {"Cmd": [123], "Labels": {}},
            }),
            f"/containers/{id_c}/json": (200, {
                "Id": id_c, "State": {"Running": True},
                "Config": {"Cmd": ["ok"], "Labels": {"com.docker.compose.project": 99}},
            }),
        }
        sock_path, _ = _start_unix_server(self, routes)
        for bad_id in (id_a[:12], id_b, id_c):
            with self.subTest(bad_id=bad_id), self.assertRaises(engine.DockerSocketError):
                engine.inspect_containers(sock_path, os.geteuid(), [bad_id])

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

    def test_socket_and_cli_produce_identical_services_and_selector_digest(self):
        import subprocess
        from sandbox.application.server_cli import ServerCliOwner

        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        home = Path(tmpdir.name).resolve()
        source = home / "deploy-src" / "hosts" / "project"
        override = home / "runtime" / "hosts" / "project" / "dev" / "compose.override.yml"
        source.mkdir(parents=True)
        override.parent.mkdir(parents=True)
        compose = source / "compose.yml"
        compose.write_text("services: {web: {image: synthetic}}\n")
        override.write_text("services: {}\n")
        commit, blob = "e" * 40, "a" * 40
        proj = "sandbox-host-project-dev"
        full_id = "f" * 64
        labels = {
            "com.docker.compose.project": proj,
            "com.docker.compose.project.config_files": f"{compose},{override}",
            "com.docker.compose.project.working_dir": str(source),
            "com.docker.compose.service": "web",
            "com.docker.compose.container-number": "1",
        }
        lifetime = {"project": "project", "environment": "dev", "kind": "stack",
                    "slug": "named", "copy_id": "1234abcd", "commit": commit,
                    "compose_project": proj, "state": "active", "ports": {}}
        summary = {"project": "project", "environment": "dev", "compose_project": proj,
                   "commit": commit, "last_apply": {"status": "succeeded"},
                   "stack": {"slug": "named", "commit": commit, "ports": {}}}
        sock_path, _ = _start_unix_server(self, {
            '/containers/json?filters=%7B%22label%22%3A%5B%22com.docker.compose.project%3Dsandbox-host-project-dev%22%5D%7D': (
                200, [{"Id": full_id}],
            ),
            f"/containers/{full_id}/json": (200, {
                "Id": full_id, "State": {"Running": True}, "Config": {"Cmd": ["web"], "Labels": labels},
            }),
        })
        owner = ServerCliOwner(os.geteuid(), str(home), str(home), "/sb", "m", "k", "r")

        def run(argv):
            if argv[:2] == ["docker", "ps"]:
                out = (full_id if "--no-trunc" in argv else full_id[:12]) + "\n"
            elif argv[:2] == ["docker", "inspect"]:
                out = json.dumps([labels[k] for k in selection._COMPOSE_PROJECTION_LABELS]) + "\n"
            elif "rev-parse" in argv:
                out = commit if argv[-1] == "HEAD" else blob
            elif "cat-file" in argv:
                out = "blob"
            elif "ls-tree" in argv:
                out = "".join(f"100644 blob {blob}\t{path}\n" for path in argv[argv.index("--") + 1:])
            elif "hash-object" in argv:
                out = "\n".join(blob for _ in argv[argv.index("--") + 1:])
            else:
                out = ""
            return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

        with patch("sandbox.hosting.lifetime.hoststore.Store.peek",
                   side_effect=lambda *a, **k: {"records": [lifetime], "invalid": [], "truncated": False}), \
                patch("sandbox.hosting.panel_records.read_server_records",
                      side_effect=lambda *a, **k: {"targets": [summary], "partial_reasons": []}), \
                patch("sandbox.hosting.recovery.repository.RecoveryRepository.load",
                      return_value={"hosts": {"box/project/dev": {}}}):
            cli_snap = selection._read_exec_snapshot(
                owner, "box", target=None, name="named", environment=None, run=run, check=lambda: None,
                docker_socket=None)
            sock_snap = selection._read_exec_snapshot(
                owner, "box", target=None, name="named", environment=None, run=run, check=lambda: None,
                docker_socket=(sock_path, owner.uid))
        self.assertEqual(sock_snap["services"], cli_snap["services"])
        self.assertEqual(sock_snap["services"], (("web", 1, full_id[:12]),))
        self.assertEqual(sock_snap["containers"], (("web", 1, full_id),))
        self.assertEqual(cli_snap["containers"], sock_snap["containers"])
        self.assertEqual(sock_snap["fingerprint"], cli_snap["fingerprint"])


if __name__ == "__main__":
    unittest.main()
